"""The ten faults expcheck can plant, and the self-test that plants each one alone.

A fault is caught when the diagnosis fails the hop where the break was made, with the cause that names it.
How a fault is planted lives in scenario.py (`cfg.inject`); this file says what each one must produce.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Callable, Sequence

from expcheck.compose import ComposeControl, ControlError, NotRunning  # noqa: F401  (re-exported for callers and tests)
from expcheck.diagnose import HopResult, evaluate_hops
from expcheck.scenario import Observation, ScenarioConfig, cleanup_warning, count_events_sent


@dataclass(frozen=True)
class Fault:
    id: str
    title: str
    hop: int  # the hop that must FAIL
    cause: str  # the cause it must name
    needs_compose: bool = False


FAULTS: dict[str, Fault] = {
    f.id: f
    for f in (
        Fault("F1", "the metric listens for Calc_Done, the app sends calc_done", 6, "event_name_case"),
        Fault("F2", "the events URL is <server>/nope/", 5, "events_url_unreachable"),
        Fault("F3", "the environment key belongs to no environment", 4, "key_rejected"),
        Fault("F4", "the experiment is created and never started", 3, "experiment_not_running"),
        Fault("F5", "conversions arrive under another identifier", 8, "conversions_not_attributed"),
        Fault("F6", "conversions are dated before the first exposure", 8, "conversions_not_attributed"),
        Fault("F7", "a variant option has no key", 3, "option_without_key"),
        Fault("F8", "the task processor is stopped", 7, "task_processor_stalled", needs_compose=True),
        Fault("F9", "the environment has no warehouse connection", 2, "no_warehouse_connection"),
        Fault("F10", "the canary batch holds an old event and a name over 256 characters", 5, "events_rejected"),
    )
}
# the compose fault goes last: if it ever leaves the task processor down, nothing else has run on top of that
ORDER = tuple(f for f in FAULTS if not FAULTS[f].needs_compose) + tuple(f for f in FAULTS if FAULTS[f].needs_compose)


def parse_inject(spec: str) -> tuple[str, ...]:
    """`all`, or a comma list such as `F1,F8` (any case, spaces allowed). Raises ValueError naming the valid ids."""
    text = spec.strip()
    if text.lower() == "all":
        return tuple(FAULTS)
    ids: list[str] = []
    for part in text.split(","):
        fid = part.strip().upper()
        if fid not in FAULTS:
            raise ValueError(f"unknown fault {part.strip()!r}; use all or a list of {', '.join(FAULTS)}")
        if fid not in ids:
            ids.append(fid)
    return tuple(ids)


def caught(fault: Fault, results: Sequence[HopResult]) -> bool:
    return any(r.hop == fault.hop and r.status == "FAIL" and r.cause == fault.cause for r in results)


@dataclass(frozen=True)
class FaultOutcome:
    status: str  # caught | MISSED | ERROR | SKIP
    results: list[HopResult]
    note: str = ""


@dataclass(frozen=True)
class SelfTest:
    server: str
    server_version: str | None
    scenario: dict
    compose_file: str | None
    control: list[HopResult]
    outcomes: dict[str, FaultOutcome]  # in table order; empty when aborted
    aborted: str | None = None
    restore_error: str | None = None  # F8: the task processor did not start again
    rest_calls: int = 0
    events_sent: int = 0
    duration_s: float = 0.0
    secrets: tuple[str, ...] = field(default=(), repr=False)
    allow_skip: bool = False
    warnings: tuple[str, ...] = ()  # one per run whose disposable organisation could not be deleted


Runner = Callable[[ScenarioConfig], tuple[object, Observation]]


def _got(results: Sequence[HopResult]) -> str:
    """What the diagnosis said instead of the expected failure."""
    failed = next((r for r in results if r.status == "FAIL"), None)
    if failed is not None:
        return f"got: FAIL {failed.name} ({failed.cause})"
    skipped = next((r for r in results if r.status == "SKIP"), None)
    if skipped is not None:
        return f"got: no failure, skipped {skipped.name}"
    return "got: every hop passed"


def run_selftest(
    cfg: ScenarioConfig,
    runner: Runner,
    *,
    evaluate: Callable[[object, Observation], list[HopResult]] = evaluate_hops,
    progress: Callable[[str], None] | None = None,
    allow_skip: bool = False,
) -> SelfTest:
    """A clean control run, then each fault alone. `runner(cfg)` returns (ledger, observation) like run_scenario."""
    say = progress or (lambda line: None)
    observed: list[Observation] = []

    def one(inject: tuple[str, ...]) -> tuple[list[HopResult], Observation]:
        tag, obs = runner(replace(cfg, inject=inject))
        observed.append(obs)
        return evaluate(tag, obs), obs

    control, control_obs = one(())
    say(f"control: {sum(r.status == 'PASS' for r in control)}/{len(control)} hops passed")
    aborted = None
    if control_obs.fatal_error:
        aborted = f"the control run died, so no fault was injected: {control_obs.fatal_error}"
    elif any(r.status == "FAIL" for r in control):
        aborted = "the control run did not pass, so no fault was injected"
    elif any(r.status == "SKIP" for r in control):
        aborted = "the control run could not be fully judged, so no fault was injected"

    done: dict[str, FaultOutcome] = {}
    restore_error = None
    for fid in ORDER if aborted is None else ():
        fault = FAULTS[fid]
        if fault.needs_compose and not cfg.compose_file:
            done[fid] = FaultOutcome("SKIP", [], "needs --compose-file (the compose file that runs the instance)")
            say(f"{fid}: skipped, needs --compose-file")
            continue
        results, obs = one((fid,))
        restore_error = obs.restore_error or restore_error
        if caught(fault, results):
            done[fid] = FaultOutcome("caught", results)
        elif obs.fatal_error:
            done[fid] = FaultOutcome("ERROR", results, obs.fatal_error)
        else:
            done[fid] = FaultOutcome("MISSED", results, _got(results))
        say(f"{fid}: {done[fid].status}")

    return SelfTest(
        server=cfg.server,
        server_version=control_obs.server_version,
        scenario={"n": cfg.n, "control_rate": cfg.control_rate, "treatment_rate": cfg.treatment_rate},
        compose_file=cfg.compose_file,
        control=control,
        outcomes={fid: done[fid] for fid in FAULTS if fid in done},
        aborted=aborted,
        restore_error=restore_error,
        rest_calls=sum(o.rest_calls for o in observed),
        events_sent=sum(count_events_sent(o) for o in observed),
        duration_s=sum(o.elapsed_s for o in observed),
        allow_skip=allow_skip,
        warnings=tuple(w for w in map(cleanup_warning, observed) if w),
    )
