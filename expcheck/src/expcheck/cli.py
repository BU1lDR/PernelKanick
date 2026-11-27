"""Command line. `expcheck run` builds a disposable experiment, sends known traffic through the real
SDK and reports on every hop between the SDK and the numbers the platform shows.

The token comes from the environment, or for a local server from the file `expcheck bootstrap` wrote, and never
from an argument, so it never lands in a shell history or a process list.
Exit codes: 0 every hop passed, 1 a hop failed, 2 expcheck could not judge or could not run.
`--inject all` is the self-test: a clean control run, then each fault alone, to show the checker catches them.
"""

from __future__ import annotations

import argparse
import math
import os
import sys
import time
from dataclasses import replace
from typing import Callable, Mapping, Sequence, TextIO

from expcheck import __version__
from expcheck.api import TESTED_SERVER_VERSION, AdapterMismatch, FlagsmithApi, Registration, register_user
from expcheck.bootstrap import bootstrap, read_token
from expcheck.compose import ComposeControl, restore_hint
from expcheck.diagnose import evaluate_hops
from expcheck.doctor import SelectionError, collect_snapshot, inspect_findings
from expcheck.faults import parse_inject, run_selftest
from expcheck.report import (
    Report,
    exit_code,
    inspect_exit_code,
    render_inspect,
    render_inspect_json,
    render_json,
    render_selftest,
    render_selftest_json,
    render_table,
    selftest_exit_code,
)
from expcheck.safety import SafetyError, check_write_target, is_cloud_host, is_local_host, redact
from expcheck.scenario import ScenarioConfig, cleanup_warning, count_events_sent, default_sdk_factory, post_events, run_scenario, send_canary

DEFAULT_SERVER = "http://localhost:8000"
KNOWN_LIFT = 0.35  # treatment conversion rate when the user names none; control defaults to 0.20
MAX_N = 10_000

ENVIRONMENT_HELP = """\
environment:
  EXPCHECK_TOKEN        API token of the instance under test; never an argument. A user token works; an organisation
                        key cannot create the disposable organisation. For a local --server the default is the token
                        `expcheck bootstrap` saved in ./.expcheck.env.
  EXPCHECK_SERVER       default for --server
  EXPCHECK_EVENTS_URL   default for --events-url
  EXPCHECK_COMPOSE_FILE default for --compose-file

exit codes:
  0  every hop passed (self-test: every fault was caught)
  1  a hop failed (self-test: a fault was missed, or the control run failed)
  2  a hop could not be judged, or the run could not start or finish (0 with --allow-skip when only skips)
"""

INSPECT_HELP = """\
environment:
  EXPCHECK_TOKEN        API token; never an argument. Self-hosted: a user token (for a local --server the default is the
                        token `expcheck bootstrap` saved in ./.expcheck.env). Flagsmith Cloud: an organisation API key
                        (Organisation Settings > API Access), which is an admin credential.
  EXPCHECK_ENVIRONMENT  the environment's key from the SDK Keys page (default for --environment)
  EXPCHECK_SERVER       default for --server

exit codes:
  0  no rule found an error (warnings and notes do not change it)
  1  at least one rule found an error
  2  the experiment could not be read, or the request was refused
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


def _experiment_id(text: str) -> int:
    if not (text.isascii() and text.isdigit() and int(text) >= 1):
        raise argparse.ArgumentTypeError("must be a whole number from 1 up (the experiment's id)")
    return int(text)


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
    run.add_argument("--inject", metavar="SPEC", help="plant faults F1 to F10 on purpose: a list such as F1,F5, or 'all' for the self-test (a control run, then every fault alone)")
    run.add_argument("--compose-file", metavar="PATH", help="the docker compose file that runs the instance; fault F8 stops and starts its task processor (default: $EXPCHECK_COMPOSE_FILE)")
    run.add_argument("--keep", action="store_true", help="do not delete the disposable organisation afterwards")
    run.add_argument("--allow-remote", action="append", metavar="HOST", help="allow writes to this one non-local host (repeatable); Flagsmith Cloud is never allowed")
    run.add_argument("--allow-skip", action="store_true", help="exit 0 when hops were skipped but none failed")
    run.add_argument("--json", action="store_true", help="print the report as JSON on stdout")
    inspect = commands.add_parser(
        "inspect", help="read one real experiment and name what is wrong with it (GET only)",
        description="Read an experiment, its metrics, its warehouse and its latest results, then judge them with nine rules (R1 to R9) "
        "taken from the documentation's troubleshooting list. It sends no traffic and changes nothing: it only compares what the platform "
        "reports with what the documentation says has to be true. --refresh adds the platform's own refresh requests, on a local instance only.",
        epilog=INSPECT_HELP, formatter_class=raw, allow_abbrev=False,
    )  # fmt: skip
    inspect.add_argument("--environment", metavar="KEY", help="the environment's key (default: $EXPCHECK_ENVIRONMENT)")
    inspect.add_argument("--server", metavar="URL", help=f"Flagsmith API to read (default: $EXPCHECK_SERVER or {DEFAULT_SERVER}); Flagsmith Cloud is https://api.flagsmith.com")
    inspect.add_argument("--experiment", type=_experiment_id, metavar="ID", help="which experiment (default: the only running one)")
    inspect.add_argument("--refresh", action="store_true", help="ask the platform to recompute results and exposures first (local instances only; the platform allows one request per 5 minutes)")
    inspect.add_argument("--api-key", action="store_true", help="send the token as an organisation API key ('Api-Key'); always the case on flagsmith.com")
    inspect.add_argument("--allow-remote", action="append", metavar="HOST", help="allow --refresh on this one non-local host (repeatable); Flagsmith Cloud is never allowed")
    inspect.add_argument("--json", action="store_true", help="print the findings as JSON on stdout")
    boot = commands.add_parser(
        "bootstrap", help="give a fresh local instance a user and save its token for run and inspect",
        description="Register a throwaway user on a local Flagsmith (the stock stack allows it) and save that user's token in "
        "./.expcheck.env, which run and inspect read when EXPCHECK_TOKEN is not set. The token is never printed. Run it again and it "
        "changes nothing while the instance still accepts the saved token; delete the file to get a new user.",
        formatter_class=raw, allow_abbrev=False,
    )  # fmt: skip
    boot.add_argument("--server", metavar="URL", help=f"Flagsmith API to register on (default: $EXPCHECK_SERVER or {DEFAULT_SERVER})")
    boot.add_argument("--allow-remote", action="append", metavar="HOST", help="allow registering on this one non-local host (repeatable); Flagsmith Cloud is never allowed")
    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    return _parser().parse_args(argv)


def _server(args: argparse.Namespace, env: Mapping[str, str]) -> str:
    return (args.server or env.get("EXPCHECK_SERVER") or DEFAULT_SERVER).rstrip("/")


def _with_saved_token(args: argparse.Namespace, env: Mapping[str, str]) -> Mapping[str, str]:
    """`env`, plus the token `expcheck bootstrap` saved when it holds none. Only a local server ever gets the saved token."""
    if env.get("EXPCHECK_TOKEN", "").strip():
        return env
    try:
        saved = read_token() if is_local_host(_server(args, env)) else None
    except SafetyError:  # not an http(s) address: the commands report that themselves
        saved = None
    return {**env, "EXPCHECK_TOKEN": saved} if saved else env


def build_config(args: argparse.Namespace, env: Mapping[str, str]) -> ScenarioConfig:
    token = env.get("EXPCHECK_TOKEN", "").strip()
    if not token:
        raise UsageError("EXPCHECK_TOKEN is not set. Put the token of the instance under test in that environment variable (it is never read from an argument), or run `expcheck bootstrap` on a fresh local instance.")
    server = _server(args, env)
    events_url = (args.events_url or env.get("EXPCHECK_EVENTS_URL") or server + "/api/").rstrip("/") + "/"  # the SDK appends v1/events to it
    treatment = args.control_rate if args.aa else KNOWN_LIFT if args.treatment_rate is None else args.treatment_rate
    try:
        inject = () if args.inject is None or _selftest(args) else parse_inject(args.inject)  # `all` is the self-test, not a fault list
    except ValueError as exc:
        raise UsageError(str(exc)) from None
    compose_file = (args.compose_file or env.get("EXPCHECK_COMPOSE_FILE") or "").strip() or None
    return ScenarioConfig(
        server=server, events_url=events_url, token=token, n=args.n, control_rate=args.control_rate, treatment_rate=treatment,
        inject=inject, compose_file=compose_file, allow_remote=tuple(args.allow_remote or ()), keep=args.keep, compute_timeout_s=args.timeout,
    )  # fmt: skip


def _selftest(args: argparse.Namespace) -> bool:
    return args.inject is not None and args.inject.strip().lower() == "all"


def _check_faults(cfg: ScenarioConfig, selftest: bool) -> None:
    """Refuse a fault request that cannot run, before anything is sent."""
    if selftest and cfg.keep:
        raise UsageError("--inject all deletes every disposable organisation it makes, so it cannot be combined with --keep.")
    needs_compose = "F8" in cfg.inject
    if needs_compose and not cfg.compose_file:
        raise UsageError("fault F8 stops the task processor, so it needs --compose-file (or EXPCHECK_COMPOSE_FILE): the docker compose file that runs the instance.")
    if cfg.compose_file and (needs_compose or selftest) and not os.path.isfile(cfg.compose_file):
        raise UsageError(f"--compose-file {cfg.compose_file}: no such file.")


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
    if obs.restore_error:
        notes += restore_hint(obs.restore_error, cfg.compose_file)
    if obs.cleanup_error:
        notes.append(cleanup_warning(obs))
    elif cfg.keep and obs.project_name:
        notes.append(f"--keep: the organisation {obs.project_name} is still on the server. expcheck never deletes it for you.")
    return notes


def _read_hint(status: int | None) -> str:
    if status is None:
        return "Check --server and that the instance is reachable."
    if status == 401:
        return "Check EXPCHECK_TOKEN (on another host than flagsmith.com, --api-key sends it as an organisation API key)."
    if status == 403:
        return "The token was accepted but is not an environment admin; every experiment route needs that, GET included."
    if status == 404:
        return "Check --environment (the environment's key from the SDK Keys page) and --server."
    return f"The REST shape may have changed: expcheck was tested against Flagsmith {TESTED_SERVER_VERSION}."


def _refresh_note(refresh: Mapping[str, int]) -> str:
    said = {202: "requested", 400: "refused (the experiment is not running, or its result is final)", 429: "throttled (one request per 5 minutes)"}
    parts = ", ".join(f"{name} {said.get(code, f'HTTP {code}')}" for name, code in refresh.items())
    return f"refresh: {parts}. The platform computes in the background: run inspect again in a minute or two to read the new numbers."


def _inspect(args: argparse.Namespace, api_factory: Callable[..., FlagsmithApi], env: Mapping[str, str], out: TextIO, err: TextIO) -> int:
    token = env.get("EXPCHECK_TOKEN", "").strip()
    env_key = (args.environment or env.get("EXPCHECK_ENVIRONMENT") or "").strip()
    server = _server(args, env)
    allow_remote = tuple(args.allow_remote or ())
    secrets = [token, env_key]
    try:
        if not token:
            raise UsageError("EXPCHECK_TOKEN is not set. Put the API token in that environment variable; it is never read from an argument.")
        if not env_key:
            raise UsageError("no environment key. Pass --environment KEY or set EXPCHECK_ENVIRONMENT (the key on the environment's SDK Keys page).")
        if args.refresh:
            check_write_target(server, allow_remote)  # refuse before reading anything; the client checks again on every write
        scheme = "Api-Key" if args.api_key or is_cloud_host(server) else "Token"
        api = api_factory(server, token, read_only=not args.refresh, scheme=scheme, allow_remote=allow_remote)
        snap = collect_snapshot(api, env_key, args.experiment, refresh=args.refresh)
        version = api.server_version()
    except (UsageError, SelectionError) as exc:
        print(f"error: {redact(str(exc), secrets)}", file=err)
        return 2
    except SafetyError as exc:
        print(f"refused: {redact(str(exc), secrets)}", file=err)
        return 2
    except AdapterMismatch as exc:
        print(f"could not read the experiment: {redact(str(exc), secrets)}", file=err)
        print(_read_hint(exc.status), file=err)
        return 2
    findings = inspect_findings(snap, snap.taken_at)
    render = render_inspect_json if args.json else render_inspect
    print(render(snap, findings, server, version, secrets), file=out)
    if snap.refresh:
        print(_refresh_note(snap.refresh), file=err)
    return inspect_exit_code(findings)


def main(
    argv: Sequence[str] | None = None,
    *,
    api_factory: Callable[..., FlagsmithApi] = FlagsmithApi,
    sdk_factory=default_sdk_factory,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    canary=send_canary,
    compose_factory: Callable[[str], ComposeControl] = ComposeControl,
    ingest=post_events,
    register: Callable[..., Registration] = register_user,
    env: Mapping[str, str] | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    real_environment = env is None  # an injected environment (the tests') never falls back to the saved token
    env = os.environ if env is None else env
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    args = parse_args(argv)
    if args.command == "bootstrap":
        return bootstrap(_server(args, env), tuple(args.allow_remote or ()), api_factory, register, out, err)
    if real_environment:
        env = _with_saved_token(args, env)
    if args.command == "inspect":
        return _inspect(args, api_factory, env, out, err)
    selftest = _selftest(args)
    try:
        cfg = build_config(args, env)
        _check_faults(cfg, selftest)
    except UsageError as exc:
        print(f"error: {exc}", file=err)
        return 2
    secrets = [cfg.token]

    def remembering(key: str, api_url: str, events_url: str):
        secrets.append(key)  # the report must not show the disposable environment's key either
        return sdk_factory(key, api_url, events_url)

    # only the faults that stop the task processor get a hand on the compose stack
    compose = compose_factory(cfg.compose_file) if cfg.compose_file and ("F8" in cfg.inject or selftest) else None
    try:
        api = api_factory(cfg.server, cfg.token, allow_remote=cfg.allow_remote)
        if selftest:
            st = run_selftest(
                cfg, lambda c: run_scenario(api, c, remembering, sleep, clock, canary, compose, ingest),
                progress=lambda line: print(line, file=err), allow_skip=args.allow_skip,
            )  # fmt: skip
            st = replace(st, secrets=tuple(secrets))
            print(render_selftest_json(st) if args.json else render_selftest(st), file=out)
            return selftest_exit_code(st)
        ledger, obs = run_scenario(api, cfg, remembering, sleep, clock, canary, compose, ingest)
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
        events_sent=count_events_sent(obs),
        secrets=tuple(secrets),
        allow_skip=args.allow_skip and not obs.fatal_error,  # a run that stopped early is never "fine"
    )  # fmt: skip
    print(render_json(report) if args.json else render_table(report), file=out)
    for note in _notes(cfg, obs):
        print(redact(note, secrets), file=err)
    return exit_code(report.results, report.allow_skip)
