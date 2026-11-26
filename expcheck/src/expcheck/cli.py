"""Command line. `expcheck run` builds a disposable experiment, sends known traffic through the real
SDK and reports on every hop between the SDK and the numbers the platform shows.

The token is read from the environment only, so it never lands in a shell history or a process list.
Exit codes: 0 every hop passed, 1 a hop failed, 2 expcheck could not judge or could not run.
"""

from __future__ import annotations

import argparse
import math
import os
import sys
import time
from typing import Callable, Mapping, Sequence, TextIO

from expcheck import __version__
from expcheck.api import TESTED_SERVER_VERSION, FlagsmithApi
from expcheck.diagnose import evaluate_hops
from expcheck.ledger import CANARY_EVENTS
from expcheck.report import Report, exit_code, render_json, render_table
from expcheck.safety import SafetyError, redact
from expcheck.scenario import ScenarioConfig, default_sdk_factory, run_scenario, send_canary

DEFAULT_SERVER = "http://localhost:8000"
KNOWN_LIFT = 0.35  # treatment conversion rate when the user names none; control defaults to 0.20
MAX_N = 10_000

ENVIRONMENT_HELP = """\
environment:
  EXPCHECK_TOKEN        API token of the instance under test (required; never an argument).
                        A user token works; an organisation key cannot create the disposable organisation.
  EXPCHECK_SERVER       default for --server
  EXPCHECK_EVENTS_URL   default for --events-url

exit codes:
  0  every hop passed
  1  a hop failed
  2  a hop could not be judged, or the run could not start or finish (0 with --allow-skip when only skips)
"""


class UsageError(Exception):
    """The environment or the arguments are unusable. Nothing was sent."""


def _number(text: str) -> float:
    try:
        return float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from None


def _count(text: str) -> int:
    value = _number(text)
    if value != int(value) or not 1 <= value <= MAX_N:  # NaN and infinity fail the range test
        raise argparse.ArgumentTypeError(f"must be a whole number from 1 to {MAX_N}")
    return int(value)


def _rate(text: str) -> float:
    value = _number(text)
    if not 0 <= value <= 1:
        raise argparse.ArgumentTypeError("must be between 0 and 1")
    return value


def _seconds(text: str) -> float:
    value = _number(text)
    if not 0 < value < math.inf:
        raise argparse.ArgumentTypeError("must be a positive number of seconds")
    return value


def _parser() -> argparse.ArgumentParser:
    raw = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(prog="expcheck", description="Check the Flagsmith Experimentation pipeline end to end.", allow_abbrev=False)
    parser.add_argument("--version", action="version", version=f"expcheck {__version__}")
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")
    run = commands.add_parser(
        "run", help="send known traffic through a disposable experiment and check every hop",
        description="Create a disposable organisation on a local Flagsmith, run one experiment with known traffic "
        "through the real SDK, compare what the platform counted with what was sent, then delete the organisation.",
        epilog=ENVIRONMENT_HELP, formatter_class=raw, allow_abbrev=False,
    )  # fmt: skip
    run.add_argument("--server", metavar="URL", help=f"Flagsmith API to test (default: $EXPCHECK_SERVER or {DEFAULT_SERVER})")
    run.add_argument("--events-url", metavar="URL", help="where the SDK sends events (default: $EXPCHECK_EVENTS_URL or <server>/api/)")
    run.add_argument("--n", type=_count, default=400, metavar="N", help=f"identities to send, 1 to {MAX_N} (default 400)")
    run.add_argument("--control-rate", type=_rate, default=0.20, metavar="R", help="conversion rate planted in the control arm (default 0.20)")
    rates = run.add_mutually_exclusive_group()
    rates.add_argument("--treatment-rate", type=_rate, metavar="R", help=f"conversion rate planted in the treatment arm (default {KNOWN_LIFT})")
    rates.add_argument("--aa", action="store_true", help="plant the same rate in both arms (an A/A test)")
    run.add_argument("--timeout", type=_seconds, default=90.0, metavar="S", help="seconds to wait for the platform's computation (default 90)")
    run.add_argument("--keep", action="store_true", help="do not delete the disposable organisation afterwards")
    run.add_argument("--allow-remote", action="append", metavar="HOST", help="allow writes to this one non-local host (repeatable); Flagsmith Cloud is never allowed")
    run.add_argument("--allow-skip", action="store_true", help="exit 0 when hops were skipped but none failed")
    run.add_argument("--json", action="store_true", help="print the report as JSON on stdout")
    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    return _parser().parse_args(argv)


def build_config(args: argparse.Namespace, env: Mapping[str, str]) -> ScenarioConfig:
    token = env.get("EXPCHECK_TOKEN", "").strip()
    if not token:
        raise UsageError("EXPCHECK_TOKEN is not set. Put the token of the instance under test in that environment variable; it is never read from an argument.")
    server = (args.server or env.get("EXPCHECK_SERVER") or DEFAULT_SERVER).rstrip("/")
    events_url = (args.events_url or env.get("EXPCHECK_EVENTS_URL") or server + "/api/").rstrip("/") + "/"  # the SDK appends v1/events to it
    treatment = args.control_rate if args.aa else KNOWN_LIFT if args.treatment_rate is None else args.treatment_rate
    return ScenarioConfig(
        server=server, events_url=events_url, token=token, n=args.n, control_rate=args.control_rate, treatment_rate=treatment,
        allow_remote=tuple(args.allow_remote or ()), keep=args.keep, compute_timeout_s=args.timeout,
    )  # fmt: skip


def _notes(cfg: ScenarioConfig, obs) -> list[str]:
    """What the table cannot say: why a run stopped early and what was left on the server."""
    notes = []
    mismatch = obs.adapter_mismatch
    if obs.fatal_error:
        notes.append(f"the run stopped early: {obs.fatal_error}")
    if mismatch is not None and mismatch.status is None:
        notes.append(f"lost contact with the server ({mismatch.route}). Check that it is still up, then run again.")
    elif mismatch is not None:
        notes.append(
            f"REST shape changed: {mismatch.route} answered HTTP {mismatch.status}. This server reports {obs.server_version or 'unknown'}; "
            f"expcheck was tested against {TESTED_SERVER_VERSION}. Run it against that release, or report this with the --json output."
        )
    if obs.cleanup_error:
        notes.append(f"warning: cleanup failed ({obs.cleanup_error}). Delete the organisation {obs.project_name} by hand.")
    elif cfg.keep and obs.project_name:
        notes.append(f"--keep: the organisation {obs.project_name} is still on the server. expcheck never deletes it for you.")
    return notes


def main(
    argv: Sequence[str] | None = None,
    *,
    api_factory: Callable[..., FlagsmithApi] = FlagsmithApi,
    sdk_factory=default_sdk_factory,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    canary=send_canary,
    env: Mapping[str, str] | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    env = os.environ if env is None else env
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    args = parse_args(argv)
    try:
        cfg = build_config(args, env)
    except UsageError as exc:
        print(f"error: {exc}", file=err)
        return 2
    secrets = [cfg.token]

    def remembering(key: str, api_url: str, events_url: str):
        secrets.append(key)  # the report must not show the disposable environment's key either
        return sdk_factory(key, api_url, events_url)

    try:
        api = api_factory(cfg.server, cfg.token, allow_remote=cfg.allow_remote)
        ledger, obs = run_scenario(api, cfg, remembering, sleep, clock, canary)
    except SafetyError as exc:
        print(f"refused: {redact(str(exc), secrets)}", file=err)
        return 2
    except KeyboardInterrupt:
        print("interrupted; cleanup ran. If an organisation named expcheck_<id> is still on the server, delete it there.", file=err)
        return 2
    report = Report(
        server=cfg.server,
        server_version=obs.server_version,
        scenario={
            "name": "a/a" if cfg.control_rate == cfg.treatment_rate else "known-lift",
            "n": cfg.n, "control_rate": cfg.control_rate, "treatment_rate": cfg.treatment_rate, "inject": list(cfg.inject),
        },
        results=evaluate_hops(ledger, obs),
        duration_s=obs.elapsed_s,
        rest_calls=obs.rest_calls,
        events_sent=obs.exposures_sent + obs.conversions_sent + (CANARY_EVENTS if obs.canary is not None else 0),
        secrets=tuple(secrets),
        allow_skip=args.allow_skip and not obs.fatal_error,  # a run that stopped early is never "fine"
    )  # fmt: skip
    print(render_json(report) if args.json else render_table(report), file=out)
    for note in _notes(cfg, obs):
        print(redact(note, secrets), file=err)
    return exit_code(report.results, report.allow_skip)
