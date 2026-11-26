"""`expcheck inspect`: read one real experiment and name what is wrong with it.

`collect_snapshot` takes one snapshot with GET calls only (`refresh=True` adds the platform's own refresh
POSTs). `inspect_findings` judges it with nine rules, R1 to R9. Nothing is sent to the instance and no
traffic is simulated: the rules only compare what the platform reports with what the documentation says
has to be true. "docs item N" is the troubleshooting list at docs.flagsmith.com/experimentation/run-an-experiment.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from expcheck.api import (
    AdapterMismatch,
    Experiment,
    ExperimentExposures,
    ExperimentResults,
    FlagsmithApi,
    Option,
    WarehouseConnection,
    WarehouseEvents,
)
from expcheck.stats import VariantStats, meets_floor, srm_p_value

SEVERITIES = ("error", "warn", "info")
GRACE = timedelta(minutes=10)  # how long a start or a refresh gets before silence counts as a fault
SRM_P = 0.001
SRM_MIN_TOTAL = 100  # the platform computes no SRM below this many identities, so neither do we
SEEN_NAMES = 8
TARGET = 120  # a fair split puts both arms at 50 identities in 8% of runs at 100 exposures, 71% at 110 and 94.5% at 120


class SelectionError(Exception):
    """The environment holds no single experiment to read, so `--experiment` is needed."""


@dataclass(frozen=True)
class Finding:
    rule: str
    severity: str
    evidence: str
    fix: str
    docs_items: tuple[int, ...] = ()


@dataclass(frozen=True)
class Snapshot:
    taken_at: datetime
    connection: WarehouseConnection | None
    experiment: Experiment
    options: tuple[Option, ...]
    metric_events: tuple[str, ...]  # the event name of each of the experiment's metrics
    events: WarehouseEvents | None  # None: no connection, or the counters could not be read
    results: ExperimentResults | None  # None: the platform never computed them
    exposures: ExperimentExposures | None
    exposed: int | None  # identities counted as exposed; None when no finished computation says
    refresh: dict[str, int] = field(default_factory=dict)  # "results" / "exposures" -> HTTP status of the refresh call


def fmt_time(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


# ---- reading ---------------------------------------------------------------------------------------


def _select(api: FlagsmithApi, env_key: str, experiment_id: int | None) -> Experiment:
    if experiment_id is not None:
        return api.get_experiment(env_key, experiment_id)
    listed = api.list_experiments(env_key)
    running = [e for e in listed if e.status == "running"]
    pool = running or listed
    if len(pool) == 1:
        return api.get_experiment(env_key, pool[0].id)  # the list leaves out the rollout shares
    if not pool:
        raise SelectionError("no experiment found on this environment: check the environment key.")
    ids = ", ".join(str(e.id) for e in pool)
    state = "several experiments are running" if running else "no experiment is running and there are several"
    raise SelectionError(f"{state} (ids {ids}): choose one with --experiment ID.")


def _exposed(results: ExperimentResults | None, exposures: ExperimentExposures | None) -> int | None:
    """A computation that has not finished says nothing, so it is never read as zero."""
    if exposures is not None and exposures.as_of is not None:
        return sum(exposures.new_identities.values())
    if results is not None and results.as_of is not None:
        return sum(v.n for v in results.variants.values())
    return None


def collect_snapshot(api: FlagsmithApi, env_key: str, experiment_id: int | None, refresh: bool = False) -> Snapshot:
    experiment = _select(api, env_key, experiment_id)
    refreshed: dict[str, int] = {}
    if refresh:
        refreshed = {"results": api.refresh_results(env_key, experiment.id), "exposures": api.refresh_exposures(env_key, experiment.id)}
    connections = api.list_warehouse_connections(env_key)
    events = None
    if connections:
        try:
            events = api.get_warehouse_events(env_key)
        except AdapterMismatch:
            events = None  # the counters are context for R1 and R3; a failed read must not hide the rest
    by_id = {m.id: m.event for m in api.list_metrics(env_key)}
    results = api.get_results(env_key, experiment.id)
    exposures = api.get_exposures(env_key, experiment.id)
    return Snapshot(
        taken_at=datetime.now(timezone.utc),
        connection=connections[0] if connections else None,
        experiment=experiment,
        options=experiment.options,
        metric_events=tuple(by_id[i] for i in experiment.metric_ids if i in by_id),
        events=events,
        results=results,
        exposures=exposures,
        exposed=_exposed(results, exposures),
        refresh=refreshed,
    )  # fmt: skip


# ---- judging ---------------------------------------------------------------------------------------


def data_as_of(s: Snapshot) -> datetime | None:
    """The oldest finished computation behind the counts: the numbers are at least that old."""
    times = [c.as_of for c in (s.results, s.exposures) if c is not None and c.as_of is not None]
    return min(times) if times else None


def _stamp(s: Snapshot) -> str:
    """The count rules read a computation that can be minutes old; say how old."""
    as_of = data_as_of(s)
    return f" (data as of {fmt_time(as_of)})" if as_of else ""


def _r1(s: Snapshot) -> list[Finding]:
    c, ev = s.connection, s.events
    if c is None:
        return [Finding("R1", "error", "this environment has no warehouse connection, so no event is stored.", "Connect a warehouse in Environment Settings > Warehouse (Cloud: the managed warehouse; self-hosted: the Flagsmith database).", (1,))]
    if c.status == "connected":
        return []
    if c.status != "pending_connection":
        return [Finding("R1", "error", f"the warehouse connection has status {c.status}, not connected.", "Open Environment Settings > Warehouse and run the connection test until it shows Connected.", (1,))]
    arrived = (
        "but the event total could not be read." if ev is None
        else "but no event has arrived (total 0): Pending does not prove an event was sent." if ev.total == 0
        else f"and {ev.total} events have arrived so far."
    )  # fmt: skip
    return [
        Finding(
            "R1", "error",
            f"the warehouse connection is pending_connection. The managed Cloud warehouse can take hours to show Connected, {arrived}",
            "Send one test event (the Warehouse tab's button, or an SDK call followed by close() so the buffer is flushed), keep the Warehouse tab open for a few minutes, then run inspect again.",
            (1, 5),
        )
    ]  # fmt: skip


def _r2(s: Snapshot, now: datetime) -> list[Finding]:
    e = s.experiment
    if e.status != "running" or s.exposed != 0 or e.started_at is None or now - e.started_at <= GRACE:
        return []
    minutes = int((now - e.started_at).total_seconds() // 60)
    return [
        Finding(
            "R2", "error",
            f"the experiment has been running for {minutes} minutes and no identity has been counted as exposed.{_stamp(s)}",
            "No exposure reaches the platform. Check in this order: every visitor has an ID before the flag is read (item 2); the flag is read with the experiment call (get_experiment_flag / useExperiment) on an SDK with events on; every variation has a key (item 3); the visitor is inside the rollout percentage (item 4); the client is flushed or closed before the process exits (item 5).",
            (2, 3, 4, 5),
        )
    ]  # fmt: skip


def _r3(s: Snapshot) -> list[Finding]:
    if not s.exposed or s.events is None or not s.events.names:
        return []
    names = s.events.names
    mine = [n for n in names if not n.startswith("$")]
    lowered = {n.lower(): n for n in mine}
    found = []
    for event in s.metric_events:
        if event in names:
            continue
        close = difflib.get_close_matches(event.lower(), lowered, n=1, cutoff=0.8)
        hint = f"Did you mean '{lowered[close[0]]}'?" if close else "Events seen: " + (", ".join(mine[:SEEN_NAMES]) or "none") + "."
        found.append(
            Finding(
                "R3", "error",
                f"the metric waits for the event '{event}', which is not among the event names in the warehouse. {hint} The name list can lag by 5 minutes.{_stamp(s)}",
                "Make the event name in the app and in the metric identical, case included, or change the metric's event.",
                (6,),
            )
        )  # fmt: skip
    return found


def _r4(s: Snapshot) -> list[Finding]:
    variants = s.results.variants if s.results is not None else {}
    if not s.exposed or not variants or not s.metric_events or s.events is None or s.metric_events[0] not in s.events.names:
        return []  # a missing event name is R3's finding
    if any(v.sum for v in variants.values()):
        return []
    return [
        Finding(
            "R4", "error",
            f"{s.exposed} identities were exposed and the event '{s.metric_events[0]}' is in the warehouse, but 0 conversions are counted in every arm.{_stamp(s)}",
            "Send the conversion event with the same identity that was exposed, after its first exposure, with a timestamp inside the experiment window: an event from before the exposure does not count.",
            (2, 7),
        )
    ]  # fmt: skip


def _stale(name: str, c: ExperimentResults | ExperimentExposures | None, now: datetime) -> list[Finding]:
    if c is None:
        return []
    fix = "The computation runs on the task processor: check that it is up, then run inspect with --refresh."
    if c.last_error_at is not None and (c.as_of is None or c.last_error_at > c.as_of):
        return [Finding("R5", "error", f"the {name} computation failed at {fmt_time(c.last_error_at)}.", fix)]
    req = c.refresh_requested_at
    if req is not None and now - req > GRACE and (c.as_of is None or c.as_of < req):
        return [Finding("R5", "error", f"the {name} computation was requested at {fmt_time(req)} and has produced nothing new since.", fix)]
    return []


def _r5(s: Snapshot, now: datetime) -> list[Finding]:
    found = _stale("results", s.results, now) + _stale("exposures", s.exposures, now)
    if not found and s.exposed is None:  # nothing finished and nothing failed: do not let "no findings" hide that the count rules did not run
        found.append(
            Finding(
                "R5", "info",
                "no finished computation of results or exposures exists yet, so the count rules (R2 to R8) were not evaluated. "
                "The platform computes only on request: use --refresh or open the experiment in the dashboard.",
                "Run inspect again in a minute or two.",
            )
        )  # fmt: skip
    return found


def eta_hours(exposed: int, started_at: datetime, now: datetime, target: int = TARGET) -> float | None:
    """Hours until `target` identities are exposed at the average rate since the start; None while no rate exists."""
    elapsed = (now - started_at).total_seconds() / 3600
    if exposed <= 0 or elapsed <= 0:
        return None
    return max(0.0, (target - exposed) / (exposed / elapsed))  # ponytail: average rate, bucketed rate if the exposure chart route is stable


def _span(hours: float) -> str:
    return f"{round(hours * 60)} min" if hours < 1 else f"{hours:.1f} h"


def _r6(s: Snapshot, now: datetime) -> list[Finding]:
    r = s.results
    if not s.exposed or r is None or r.as_of is None:
        return []
    short = []
    for arm in s.experiment.shares or r.variants:
        v = r.variants.get(arm, VariantStats(0, 0.0, 0.0))
        if not meets_floor(v):
            short.append(f"{arm} {v.n} identities, {v.sum:g} conversions")
    if not short:
        return []
    eta = eta_hours(s.exposed, s.experiment.started_at, now) if s.experiment.started_at else None
    pace = f" At the average rate so far, {TARGET} exposed identities (where both arms usually reach 50) arrive in about {_span(eta)}." if eta else ""
    return [
        Finding(
            "R6", "info",
            f"below the floor of 50 identities and 5 conversions per arm: {'; '.join(short)}.{pace}{_stamp(s)}",
            "Nothing is wrong. The dashboard shows no interval until every arm reaches the floor: wait for more traffic.",
        )
    ]  # fmt: skip


def _r7(s: Snapshot) -> list[Finding]:
    r, shares = s.results, s.experiment.shares
    if not s.exposed or r is None or r.as_of is None:
        return []
    p, how = r.srm_p_value, "reported by the platform"
    if p is None:
        observed = [r.variants[arm].n if arm in r.variants else 0 for arm in shares]
        if sum(observed) < SRM_MIN_TOTAL:
            return []
        p, how = srm_p_value(observed, list(shares.values())), "recomputed from the identity counts"
    if p is None or p >= SRM_P:
        return []
    split = ", ".join(f"{arm} {share:g}%" for arm, share in shares.items())
    return [
        Finding(
            "R7", "error",
            f"sample ratio mismatch: p = {p:.4g} ({how}) against the allocation {split}.{_stamp(s)}",
            "Do not trust this result. The arms are not the size the allocation promised: look for bots or link previews that skip the flag read, a flag read in one place and rendered in another, or a visitor ID that changes.",
        )
    ]  # fmt: skip


def _r8(s: Snapshot) -> list[Finding]:
    n = s.exposures.excluded_identities if s.exposures is not None else None
    if s.exposed is None or not n:
        return []
    return [
        Finding(
            "R8", "warn",
            f"{n} identit{'y was' if n == 1 else 'ies were'} exposed to more than one variant and left out of the results.{_stamp(s)}",
            "Keep one visitor ID per person for good: store it and never mint a new one per request.",
            (2,),
        )
    ]  # fmt: skip


def _r9(s: Snapshot) -> list[Finding]:
    bad = [o for o in s.options if not o.key]
    if not bad:
        return []
    ids = ", ".join(str(o.id) for o in bad)
    return [
        Finding(
            "R9", "error",
            f"option{'s' if len(bad) > 1 else ''} {ids} of the flag {'have' if len(bad) > 1 else 'has'} no key, so the platform does not count {'them' if len(bad) > 1 else 'it'}.",
            "Give every variation a key in the flag's settings: an experiment arm is its key.",
            (3,),
        )
    ]  # fmt: skip


def inspect_findings(s: Snapshot, now: datetime) -> list[Finding]:
    """Errors first, then warnings, then notes; inside a severity by rule."""
    counted = s.exposed is not None  # the count rules read a finished computation or nothing
    found = _r1(s) + _r5(s, now) + _r9(s)
    if counted:
        found += _r2(s, now) + _r3(s) + _r4(s) + _r6(s, now) + _r7(s) + _r8(s)
    return sorted(found, key=lambda f: (SEVERITIES.index(f.severity), f.rule))
