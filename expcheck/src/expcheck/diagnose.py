"""Turn what was sent (the ledger) and what the platform showed (the observation) into one verdict per hop.

Pure functions: no network, no clock. A hop fails with a named cause and a fix, is skipped when it
cannot be judged (blocked by an earlier hop, or not observed), and passes only when its own check held.
The functions never see which fault was injected: the verdict has to come from the facts alone.
"""

from __future__ import annotations

import difflib
import math
from collections import Counter
from dataclasses import dataclass
from typing import Callable, Iterable

from expcheck.api import CONTROL
from expcheck.ledger import CANARY_EVENTS, Ledger
from expcheck.scenario import CANARY_EVENT, OPTION, OPTION_SHARE, Observation, advanced, expected_events
from expcheck.stats import VariantStats, compare_to_control, interval_spans_zero, meets_floor, srm_p_value

HOPS = ("instance", "warehouse", "setup", "evaluation", "transport", "metric-name", "compute", "attribution", "stats")
DEPENDS_ON = {2: (1,), 3: (2,), 4: (3,), 5: (4,), 6: (5,), 7: (3,), 8: (6, 7), 9: (8,)}
STATS_TOLERANCE = 1e-6  # the platform's payload keeps full double precision, so a true match agrees far closer than this


@dataclass(frozen=True)
class HopResult:
    hop: int
    name: str
    status: str  # "PASS", "FAIL" or "SKIP"
    detail: str
    cause: str | None
    fix: str | None
    docs_items: tuple[int, ...]


@dataclass(frozen=True)
class Cause:
    id: str
    hop: int
    docs_items: tuple[int, ...]  # the numbered items of the docs' troubleshooting list (run-an-experiment)
    fix: str


_DEBUG = "logging.getLogger('flagsmith').setLevel(logging.DEBUG)"

CAUSES: dict[str, Cause] = {
    c.id: c
    for c in (
        Cause("instance_unreachable", 1, (), "Nothing answered at the server URL. Check the URL and that the instance is up (docker compose ps), then run again."),
        Cause("instance_error", 1, (), "The server answered the first call with an error. Read its log (docker compose logs flagsmith), then run again."),
        Cause("token_rejected", 1, (), "The token was refused. Set EXPCHECK_TOKEN to a valid one: a user token uses the Token scheme, an organisation key the Api-Key scheme (--auth-scheme)."),
        Cause("experiments_route_missing", 1, (), "The server answered 404. The URL must be the API host itself (for example http://localhost:8000), not the dashboard address or a path under it."),
        Cause("no_warehouse_connection", 2, (1,), "The environment has no warehouse connection, so nothing is counted. Self-hosted: pick 'Flagsmith database' under Environment Settings > Warehouse."),
        Cause("warehouse_not_connected", 2, (1,), "The warehouse connection is not 'connected' yet. Cloud: send the test event and reopen the Warehouse tab; it can take minutes."),
        Cause("option_without_key", 3, (3,), "A variation has no key, so the platform leaves it out of the count. Give every option a key."),
        Cause("experiment_not_running", 3, (), "The experiment is not running, and exposures exist only while it runs. Start it, then run again."),
        Cause("key_rejected", 4, (), "The server refused the environment key (HTTP 401 or 403). Use a key of the environment the experiment lives in; the SDK stops sending events after a 401 or 403."),
        Cause("evaluation_failed", 4, (), f"The SDK raised while evaluating the flag. Turn on its debug logging (Python: {_DEBUG}) and read the first error."),
        Cause("not_enrolled", 4, (2, 4), "Some identities got no variant. Check that the flag is enabled, the identity is inside the rollout percentage, every option has a key and the identifier is stable."),
        Cause("events_url_unreachable", 5, (), "The events endpoint did not answer or answered an error. A self-hosted events URL ends in /api/ (the SDK adds v1/events) and the warehouse must be 'Flagsmith database'."),
        Cause("events_rejected", 5, (7,), "The server took the request but dropped the event, for the reason shown. The SDK never reads that reply, so such events vanish without a log. Check the name length, the 10 day timestamp window and the field sizes."),
        Cause("events_missing", 5, (5,), f"Fewer events arrived than were sent. Call flush_events() and close() before the process exits and turn on the SDK's debug logging ({_DEBUG}) to see failed sends."),
        Cause("events_duplicated", 5, (), "More events arrived than were sent. A common cause is a retry: the SDK waits 3 s for a reply, and if a slow server stored the batch after that, the SDK sends it again (look for 'Read timed out' in its debug log). Otherwise something else writes to this environment, or the run was repeated against it."),
        Cause("event_name_case", 6, (6,), "Event names must match exactly, case included. Rename the metric's event or the tracked event so both read the same."),
        Cause("event_name_near_miss", 6, (6,), "The tracked event is spelled differently from the metric's event. Names must match exactly: fix one of them."),
        Cause("event_name_absent", 6, (6,), "No event with the metric's name reached the warehouse. Track it with exactly that name, for an identity that was exposed."),
        Cause("task_processor_stalled", 7, (), "The computation never finished. Results are computed by the task processor: check that it is running (docker compose ps) and that TASK_RUN_METHOD=TASK_PROCESSOR."),
        Cause("compute_error", 7, (), "The platform reported an error while computing, or refused the refresh. Read the API and task processor logs."),
        Cause("refresh_throttled", 7, (), "A results refresh is limited to one per 5 minutes. Wait, then run again. This is not a failure."),
        Cause("conversions_not_attributed", 8, (), "Use the same identifier for the exposure and the conversion, and track the conversion after the first exposure: events before an identity's first exposure are not counted."),
        Cause("counts_mismatch", 8, (), "The platform counted differently from what was sent. Check the SDK's debug log for failed sends and that every identity kept one variant; if it repeats, report it with the --json output."),
        Cause("identities_excluded", 8, (), "The platform left identities out because they saw more than one variant. Keep one stable identifier per visitor and do not change the variations while the experiment runs."),
        Cause("below_floor", 8, (), "The platform shows no numbers until every arm has 50 identities and 5 conversions. Run again with a larger --n or higher rates."),
        Cause("stats_mismatch", 9, (), "The platform's lift, interval or chance to win differ from the recomputation of its own counts. Do not trust the dashboard's reading of this experiment; report it with the --json output and the server version."),
        Cause("stats_undefined", 9, (), "The lift needs 2 identities in each arm and a control that converted. Run again with a larger --n or higher rates."),
    )
}


def _result(hop: int, status: str, detail: str, cause_id: str | None = None) -> HopResult:
    cause = CAUSES[cause_id] if cause_id else None
    return HopResult(hop, HOPS[hop - 1], status, detail, cause_id, cause.fix if cause else None, cause.docs_items if cause else ())


def _pass(hop: int, detail: str) -> HopResult:
    return _result(hop, "PASS", detail)


def _fail(hop: int, cause_id: str, detail: str) -> HopResult:
    return _result(hop, "FAIL", detail, cause_id)


def _skip(hop: int, detail: str, cause_id: str | None = None) -> HopResult:
    return _result(hop, "SKIP", detail, cause_id)


def _unobserved(hop: int, obs: Observation) -> HopResult:
    return _skip(hop, "not observed" + (f": {obs.fatal_error}" if obs.fatal_error else ""))


def _ordered(arms: Iterable[str]) -> list[str]:
    return sorted(arms, key=lambda arm: (arm != CONTROL, arm))


def _count(x: float) -> str:
    return str(int(x)) if float(x).is_integer() else str(x)


def _instance(ledger: Ledger | None, obs: Observation) -> HopResult:
    status = obs.instance_status
    if status is None:
        if obs.instance_error is None:
            return _unobserved(1, obs)
        return _fail(1, "instance_unreachable", obs.instance_error)
    if status in (401, 403):
        return _fail(1, "token_rejected", f"HTTP {status}")
    if status == 404:
        return _fail(1, "experiments_route_missing", "HTTP 404")
    if not 200 <= status < 300:
        return _fail(1, "instance_error", f"HTTP {status}")
    return _pass(1, "API reachable, token valid" + (f", server {obs.server_version}" if obs.server_version else ""))


def _warehouse(ledger: Ledger | None, obs: Observation) -> HopResult:
    conn = obs.connection
    if conn is None:
        if obs.fatal_error:
            return _unobserved(2, obs)
        return _fail(2, "no_warehouse_connection", "the environment has no warehouse connection")
    if conn.status != "connected":
        return _fail(2, "warehouse_not_connected", f"status {conn.status}")
    return _pass(2, f"connected ({conn.source or conn.kind})")


def _setup(ledger: Ledger | None, obs: Observation) -> HopResult:
    if obs.experiment_status is None or obs.metric is None or not obs.options:
        return _unobserved(3, obs)
    keyless = sum(1 for option in obs.options if not option.key)
    if keyless:
        return _fail(3, "option_without_key", f"{keyless} of {len(obs.options)} options have no key")
    if obs.experiment_status != "running":
        return _fail(3, "experiment_not_running", f"status {obs.experiment_status}")
    return _pass(3, f"option keys ok, metric {obs.metric.event}, experiment running")


def _evaluation(ledger: Ledger | None, obs: Observation) -> HopResult:
    evaluations = list(obs.evaluations.values())
    if not evaluations:
        return _unobserved(4, obs)
    total = len(evaluations)
    errors = [e for e in evaluations if e.error is not None]
    refused = [e for e in errors if e.http_status in (401, 403)]
    if refused:
        return _fail(4, "key_rejected", f"HTTP {refused[0].http_status} for {len(refused)}/{total} evaluations")
    if errors:
        return _fail(4, "evaluation_failed", f"{len(errors)}/{total} evaluations raised: {errors[0].error}")
    arms = Counter(e.arm for e in evaluations if e.arm is not None)
    enrolled = sum(arms.values())
    if enrolled < total:
        outside = sum(1 for e in evaluations if not e.in_experiment)
        return _fail(4, "not_enrolled", f"{enrolled}/{total} identities enrolled ({outside} outside the experiment, {total - enrolled - outside} with no variant)")
    return _pass(4, f"{enrolled}/{total} identities enrolled ({', '.join(f'{arm} {arms[arm]}' for arm in _ordered(arms))})")


def _transport(ledger: Ledger | None, obs: Observation) -> HopResult:
    canary, events = obs.canary, obs.events
    if ledger is None or canary is None or events is None:
        return _unobserved(5, obs)
    status = canary.status
    if status in (401, 403):
        return _fail(5, "key_rejected", f"the events endpoint answered HTTP {status}")
    if status == 400 or (status is not None and status < 300 and canary.rejected):
        return _fail(5, "events_rejected", "canary rejected by the server: " + ("; ".join(canary.rejected) or f"HTTP {status}"))
    if status is None or status >= 400:
        return _fail(5, "events_url_unreachable", f"canary POST failed: {canary.error or 'no answer'}" if status is None else f"the events endpoint answered HTTP {status}")
    want = expected_events(ledger, canary)
    seen = (obs.events_retry or events).total
    if seen < want:
        return _fail(5, "events_missing", f"sent {want} events, warehouse saw {seen}")
    if seen > want:
        return _fail(5, "events_duplicated", f"sent {want} events, warehouse saw {seen}")
    return _pass(5, f"sent {obs.exposures_sent} exposures + {obs.conversions_sent} conversions + {CANARY_EVENTS} canary, warehouse saw {seen}, canary rejected={len(canary.rejected)}")


def _metric_name(ledger: Ledger | None, obs: Observation) -> HopResult:
    metric, events = obs.metric, obs.events
    if metric is None or events is None:
        return _unobserved(6, obs)
    event = metric.event
    if event in events.names:
        return _pass(6, f"{event} present")
    seen = (obs.events_retry or events).total
    theirs = [name for name in events.names if not name.startswith("$") and name != CANARY_EVENT]  # not ours, not the platform's
    head = f'metric listens for "{event}"; warehouse has '
    for name in theirs:
        if name.lower() == event.lower():
            return _fail(6, "event_name_case", f'{head}"{name}" ({seen} events)')
    close = difflib.get_close_matches(event, theirs, n=1, cutoff=0.8)
    if close:
        return _fail(6, "event_name_near_miss", f'{head}"{close[0]}" ({seen} events)')
    return _fail(6, "event_name_absent", f"{head}no event with that name ({seen} events)")


def _compute_state(label: str, comp, refresh_status: int | None, obs: Observation) -> tuple[str, str]:
    """(state, text) of one computation: ok, throttled, refused, error, stalled or unobserved."""
    if refresh_status is None:
        return "unobserved", ""
    if refresh_status == 429:
        return "throttled", f"{label} refresh answered 429 twice"
    if refresh_status != 202:
        return "refused", f"{label} refresh answered HTTP {refresh_status}"
    if comp is None:
        return ("unobserved", "") if obs.fatal_error else ("stalled", label)
    if comp.last_error_at is not None:
        return "error", f"{label} computation reported an error at {comp.last_error_at.isoformat()}"
    if not advanced(comp):
        return "stalled", label
    return "ok", ""


def _compute(ledger: Ledger | None, obs: Observation) -> HopResult:
    states = [
        (state, text)
        for state, text in (
            _compute_state("results", obs.results, obs.results_refresh_status, obs),
            _compute_state("exposures", obs.exposures, obs.exposures_refresh_status, obs),
        )
    ]

    def texts(*wanted: str) -> list[str]:
        return [text for state, text in states if state in wanted]

    if texts("error", "refused"):
        return _fail(7, "compute_error", "; ".join(texts("error", "refused")))
    if texts("stalled"):
        return _fail(7, "task_processor_stalled", f"{' and '.join(texts('stalled'))} did not finish (as_of never reached the refresh request)")
    if texts("throttled"):
        return _skip(7, "; ".join(texts("throttled")), "refresh_throttled")
    if any(state == "unobserved" for state, _ in states):
        return _unobserved(7, obs)
    took = f" in {obs.compute_seconds:.1f} s" if obs.compute_seconds is not None else ""
    return _pass(7, f"as_of advanced{took}")


def _attribution(ledger: Ledger | None, obs: Observation) -> HopResult:
    results, exposures = obs.results, obs.exposures
    if ledger is None or results is None or exposures is None:
        return _unobserved(8, obs)
    expected, seen = ledger.per_arm(), results.variants
    arms = _ordered(set(expected) | set(seen))
    zero = VariantStats(0, 0, 0)
    sent_conversions = sum(v.sum for v in expected.values())
    if seen and sent_conversions > 0 and all(v.sum == 0 for v in seen.values()):
        return _fail(
            8,
            "conversions_not_attributed",
            f"the platform counted 0 conversions in every arm; the ledger sent {_count(sent_conversions)}. Either the conversions used a "
            "different identifier than the exposures, or they were timestamped before the first exposure. The REST results cannot tell these apart.",
        )
    excluded = exposures.excluded_identities or 0
    if excluded > 0:
        return _fail(8, "identities_excluded", f"{excluded} identities were left out because they saw more than one variant")
    identities = [f"{a}: ledger {expected.get(a, zero).n}, platform {seen.get(a, zero).n}" for a in arms if expected.get(a, zero).n != seen.get(a, zero).n]
    conversions = [
        f"{a}: ledger {_count(expected.get(a, zero).sum)}, platform {_count(seen.get(a, zero).sum)}"
        for a in arms
        if expected.get(a, zero).sum != seen.get(a, zero).sum
    ]
    if identities or conversions:
        parts = ([f"conversions differ ({'; '.join(conversions)})"] if conversions else []) + ([f"identities differ ({'; '.join(identities)})"] if identities else [])
        return _fail(8, "counts_mismatch", ", ".join(parts))
    low = [f"{a} has {expected[a].n} identities and {_count(expected[a].sum)} conversions" for a in _ordered(expected) if not meets_floor(expected[a])]
    if low:
        return _skip(8, f"counts match the ledger, but {'; '.join(low)}; the dashboard shows nothing until every arm has 50 identities and 5 conversions", "below_floor")
    return _pass(8, ", ".join(f"{a} {expected[a].n}/{_count(expected[a].sum)}" for a in _ordered(expected)) + ": matches ledger")


def _statistics(ledger: Ledger | None, obs: Observation) -> HopResult:
    """Recompute the dashboard's lift, interval and chance to win from the counts the ledger proved right (hop 8)."""
    results = obs.results
    if ledger is None or results is None:
        return _unobserved(9, obs)
    arms, zero = ledger.per_arm(), VariantStats(0, 0, 0)
    control, treatment = arms.get(CONTROL, zero), arms.get(OPTION, zero)
    want = compare_to_control(control, treatment)
    if want is None:
        return _skip(
            9,
            f"the lift is undefined for control {control.n}/{_count(control.sum)}, treatment {treatment.n}/{_count(treatment.sum)}: "
            "it needs 2 identities in each arm and a control that converted",
            "stats_undefined",
        )
    got = results.inference
    if got is None:
        return _fail(9, "stats_mismatch", "the platform reported no statistics although both arms are over the floors")
    pairs = [("lift", got.lift, want.lift), ("ci_low", got.ci_low, want.ci_low), ("ci_high", got.ci_high, want.ci_high)]
    pairs.append(("chance_to_win", got.chance_to_win, want.chance_to_win))
    reported = results.srm_p_value  # null for experiments set up the documented way: only a value the platform gives is checked
    if reported is not None:
        pairs.append(("srm_p_value", reported, srm_p_value([control.n, treatment.n], [100 - OPTION_SHARE, OPTION_SHARE])))
    wrong = [f"{name}: platform {theirs:.6g}, recomputed {ours:.6g}" for name, theirs, ours in pairs if not math.isclose(theirs, ours, rel_tol=STATS_TOLERANCE, abs_tol=STATS_TOLERANCE)]
    if wrong:
        return _fail(9, "stats_mismatch", "; ".join(wrong))
    spans = "spans zero" if interval_spans_zero(want) else "excludes zero"
    srm_note = f", SRM p {reported:.3g}" if reported is not None else ""
    return _pass(9, f"lift {want.lift:+.1%} ({want.ci_low:+.1%} to {want.ci_high:+.1%}, {spans}), chance to win {want.chance_to_win:.1%}{srm_note}: matches the recomputation")


_CHECKS: tuple[Callable[[Ledger | None, Observation], HopResult], ...] = (
    _instance,
    _warehouse,
    _setup,
    _evaluation,
    _transport,
    _metric_name,
    _compute,
    _attribution,
    _statistics,
)


def evaluate_hops(ledger: Ledger | None, obs: Observation) -> list[HopResult]:
    """One result per hop, in order. A hop whose dependency did not pass is skipped, naming the hop that stopped it."""
    results: list[HopResult] = []
    stoppers: dict[int, tuple[int, ...]] = {}  # hop -> the hops (FAIL or first SKIP) that keep it from passing
    for number, check in enumerate(_CHECKS, start=1):
        blockers: list[int] = []
        for dep in DEPENDS_ON.get(number, ()):
            blockers += [s for s in stoppers[dep] if s not in blockers]
        result = _skip(number, "blocked by " + " and ".join(HOPS[b - 1] for b in blockers)) if blockers else check(ledger, obs)
        results.append(result)
        stoppers[number] = () if result.status == "PASS" else (tuple(blockers) or (number,))
    return results
