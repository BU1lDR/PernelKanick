"""`expcheck inspect`: one read-only snapshot of a real experiment, judged by nine rules (R1 to R9)."""

import io
import json
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
import requests

from expcheck.api import (
    TESTED_SERVER_VERSION,
    AdapterMismatch,
    Experiment,
    ExperimentExposures,
    ExperimentResults,
    FlagsmithApi,
    Option,
    WarehouseConnection,
    WarehouseEvents,
)
from expcheck.cli import main
from expcheck.doctor import Finding, SelectionError, Snapshot, _exposed, collect_snapshot, eta_hours, fmt_time, inspect_findings
from expcheck.report import inspect_exit_code, render_inspect, render_inspect_json
from expcheck.safety import SafetyError
from expcheck.stats import VariantStats
from tests.unit.fake_session import ENV_KEY, FakeSession, fixture

NOW = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
MINUTE = timedelta(minutes=1)
AS_OF = NOW - 2 * MINUTE
KEY = "abc123"
TOKEN = "tok-secret-456"
FIXTURES = ("experiment_list", "experiment_get", "metric_list", "warehouse_list", "warehouse_events", "results_after", "exposures_after")


# ---- snapshots -----------------------------------------------------------------------------------


def arms(control=(203, 41), treatment=(197, 69)):
    return {"control": VariantStats(control[0], control[1], control[1]), "treatment": VariantStats(treatment[0], treatment[1], treatment[1])}


def results(variants=None, p=0.9, as_of=AS_OF, requested=AS_OF - MINUTE, error=None):
    return ExperimentResults(as_of, requested, error, False, arms() if variants is None else variants, p, None)


def exposures(new=None, excluded=0, as_of=AS_OF, requested=AS_OF - MINUTE, error=None):
    return ExperimentExposures(as_of, requested, error, False, excluded, {"control": 203, "treatment": 197} if new is None else new)


def healthy() -> Snapshot:
    options = (Option(6, "treatment", "treatment"),)
    experiment = Experiment(4, "exp", "running", 5, NOW - 120 * MINUTE, (7,), {"control": 50.0, "treatment": 50.0}, options)
    return Snapshot(
        taken_at=NOW,
        connection=WarehouseConnection(1, "postgres", "connected", "flagsmith_database"),
        experiment=experiment,
        options=options,
        metric_events=("calc_done",),
        events=WarehouseEvents(511, ("$flag_exposure", "calc_done")),
        results=results(),
        exposures=exposures(),
        exposed=400,
    )


def started(snap: Snapshot, minutes_ago: int) -> Snapshot:
    return replace(snap, experiment=replace(snap.experiment, started_at=NOW - minutes_ago * MINUTE))


def nothing_exposed(minutes_ago: int) -> Snapshot:
    snap = replace(healthy(), exposed=0, results=results({}), exposures=exposures({}))
    return started(snap, minutes_ago)


def rules(findings) -> list[str]:
    return [f.rule for f in findings]


def one(findings, rule):
    (found,) = [f for f in findings if f.rule == rule]
    return found


# ---- the rules -----------------------------------------------------------------------------------


def test_healthy_snapshot_has_no_findings():
    assert inspect_findings(healthy(), NOW) == []


def test_r1_no_connection():
    findings = inspect_findings(replace(healthy(), connection=None, events=None), NOW)
    f = one(findings, "R1")
    assert f.severity == "error" and "no warehouse connection" in f.evidence and f.docs_items == (1,)


def test_r1_pending_connection():
    snap = replace(healthy(), connection=WarehouseConnection(1, "flagsmith", "pending_connection", None), events=WarehouseEvents(3, ()))
    f = one(inspect_findings(snap, NOW), "R1")
    assert f.severity == "error" and "pending_connection" in f.evidence and "hours" in f.evidence and f.docs_items == (1, 5)


def test_r1_a_connection_that_is_neither_connected_nor_pending_says_its_status():
    snap = replace(healthy(), connection=WarehouseConnection(1, "flagsmith", "error", None))
    f = one(inspect_findings(snap, NOW), "R1")
    assert "error" in f.evidence and "hours" not in f.evidence


@pytest.mark.parametrize(
    ("events", "needle", "present"),
    [
        (WarehouseEvents(0, ()), "no event has arrived", True),
        (WarehouseEvents(3, ()), "no event has arrived", False),
        (None, "could not be read", True),
    ],
)
def test_r1_pending_says_what_the_event_total_shows(events, needle, present):
    snap = replace(healthy(), connection=WarehouseConnection(1, "flagsmith", "pending_connection", None), events=events)
    assert (needle in one(inspect_findings(snap, NOW), "R1").evidence) is present


def test_r2_boundary():
    assert "R2" in rules(inspect_findings(nothing_exposed(11), NOW))
    assert "R2" not in rules(inspect_findings(nothing_exposed(10), NOW))  # ten minutes exactly is still the grace period
    assert "R2" not in rules(inspect_findings(nothing_exposed(9), NOW))


def test_r2_needs_a_running_experiment_and_a_known_zero():
    paused = replace(nothing_exposed(60), experiment=replace(nothing_exposed(60).experiment, status="paused"))
    unknown = replace(nothing_exposed(60), exposed=None)
    no_start = replace(nothing_exposed(60), experiment=replace(nothing_exposed(60).experiment, started_at=None))
    assert "R2" not in rules(inspect_findings(paused, NOW))
    assert "R2" not in rules(inspect_findings(unknown, NOW))  # None means unknown, not zero
    assert "R2" not in rules(inspect_findings(no_start, NOW))  # no start time, no clock to hold it against


def test_r2_evidence_counts_the_minutes_and_names_the_checks():
    f = one(inspect_findings(nothing_exposed(25), NOW), "R2")
    assert f.severity == "error" and "25 minutes" in f.evidence and f.docs_items == (2, 3, 4, 5)


def test_r3_near_miss_and_caveat():
    snap = replace(healthy(), metric_events=("Calc_Done",))
    f = one(inspect_findings(snap, NOW), "R3")
    assert f.severity == "error" and "Did you mean 'calc_done'?" in f.evidence and "5 minutes" in f.evidence and f.docs_items == (6,)


def test_r3_without_a_near_miss_lists_the_names_seen():
    f = one(inspect_findings(replace(healthy(), metric_events=("signup",)), NOW), "R3")
    assert "signup" in f.evidence and "calc_done" in f.evidence and "Did you mean" not in f.evidence
    assert "$flag_exposure" not in f.evidence  # the platform's own event is not one of the app's names


def test_r3_catches_a_typo_not_only_a_case_change():
    f = one(inspect_findings(replace(healthy(), metric_events=("calc_don",)), NOW), "R3")
    assert "Did you mean 'calc_done'?" in f.evidence


def test_r3_a_partly_similar_name_is_not_called_a_near_miss():
    f = one(inspect_findings(replace(healthy(), metric_events=("calc",)), NOW), "R3")
    assert "Did you mean" not in f.evidence and "Events seen: calc_done." in f.evidence


def test_r3_lists_at_most_eight_names_seen():
    names = ("$flag_exposure", *(f"ev_{c}" for c in "abcdefghij"))
    snap = replace(healthy(), metric_events=("signup",), events=WarehouseEvents(99, names))
    assert "Events seen: ev_a, ev_b, ev_c, ev_d, ev_e, ev_f, ev_g, ev_h. The name list" in one(inspect_findings(snap, NOW), "R3").evidence


def test_times_are_shown_in_utc_whatever_the_offset():
    assert fmt_time(datetime(2026, 11, 26, 17, 30, tzinfo=timezone(timedelta(hours=5, minutes=30)))) == "2026-11-26 12:00 UTC"


def test_r3_names_every_missing_event_and_skips_what_it_cannot_judge():
    two = inspect_findings(replace(healthy(), metric_events=("one", "two")), NOW)
    assert rules(two) == ["R3", "R3"]
    assert "R3" not in rules(inspect_findings(replace(healthy(), metric_events=("one",), exposed=None), NOW))
    assert "R3" not in rules(inspect_findings(replace(healthy(), metric_events=("one",), events=None), NOW))
    assert "R3" not in rules(inspect_findings(replace(nothing_exposed(60), metric_events=("one",)), NOW))  # R2's job


def test_r4_zero_conversions():
    snap = replace(healthy(), results=results(arms((60, 0), (60, 0))), exposed=120)
    f = one(inspect_findings(snap, NOW), "R4")
    assert f.severity == "error" and "calc_done" in f.evidence and "0 conversions" in f.evidence and f.docs_items == (2, 7)


def test_r4_is_quiet_when_any_arm_converted_or_the_event_is_missing():
    one_converted = replace(healthy(), results=results(arms((60, 0), (60, 7))), exposed=120)
    assert "R4" not in rules(inspect_findings(one_converted, NOW))
    missing = replace(healthy(), results=results(arms((60, 0), (60, 0))), exposed=120, metric_events=("signup",))
    assert "R4" not in rules(inspect_findings(missing, NOW))  # R3 explains it
    nobody = replace(healthy(), results=results(arms((0, 0), (0, 0))), exposed=0, exposures=exposures({}))
    assert "R4" not in rules(inspect_findings(nobody, NOW))  # nobody exposed is R2's finding, not "0 conversions"


@pytest.mark.parametrize("which", ["results", "exposures"])
def test_r5_requested_but_never_finished(which):
    def pending(minutes):
        maker = results if which == "results" else exposures
        return replace(healthy(), exposed=None, **{which: maker(as_of=None, requested=NOW - minutes * MINUTE), **({"results": None} if which == "exposures" else {"exposures": None})})

    f = one(inspect_findings(pending(11), NOW), "R5")
    assert f.severity == "error" and which in f.evidence
    for minutes in (9, 10):  # ten minutes exactly is still the grace period
        assert [x for x in inspect_findings(pending(minutes), NOW) if x.rule == "R5" and x.severity == "error"] == []


@pytest.mark.parametrize("which", ["results", "exposures"])
def test_r5_stale_after_new_request(which):
    maker = results if which == "results" else exposures

    def stale(minutes):
        return replace(healthy(), **{which: maker(as_of=NOW - 30 * MINUTE, requested=NOW - minutes * MINUTE)})

    f = one(inspect_findings(stale(11), NOW), "R5")
    assert f.severity == "error" and which in f.evidence
    assert "R5" not in rules(inspect_findings(stale(9), NOW))
    assert "R5" not in rules(inspect_findings(stale(10), NOW))  # ten minutes exactly is still the grace period


@pytest.mark.parametrize("which", ["results", "exposures"])
def test_r5_a_refresh_that_finished_when_it_was_requested_is_not_stale(which):
    maker = results if which == "results" else exposures
    done = NOW - 30 * MINUTE
    assert "R5" not in rules(inspect_findings(replace(healthy(), **{which: maker(as_of=done, requested=done)}), NOW))


@pytest.mark.parametrize(("minutes_after", "fires"), [(-10, False), (0, False), (1, True)])
def test_r5_an_error_older_than_the_finished_result_is_history(minutes_after, fires):
    snap = replace(healthy(), results=results(error=AS_OF + minutes_after * MINUTE))
    assert ("R5" in rules(inspect_findings(snap, NOW))) is fires


def test_r5_never_requested_is_info():
    snap = replace(healthy(), results=None, exposures=None, exposed=None)
    findings = inspect_findings(snap, NOW)
    f = one(findings, "R5")
    assert f.severity == "info" and "--refresh" in f.evidence
    assert not {"R2", "R3", "R4", "R6", "R7", "R8"} & set(rules(findings))


def test_r5_a_recent_unfinished_computation_never_reads_as_no_findings():
    snap = replace(healthy(), results=results(as_of=None, requested=NOW - 5 * MINUTE), exposures=None, exposed=None)
    f = one(inspect_findings(snap, NOW), "R5")  # asked 5 minutes ago: too soon for an error, still no proof of health
    assert f.severity == "info" and "not evaluated" in f.evidence


@pytest.mark.parametrize("which", ["results", "exposures"])
def test_r5_last_error(which):
    maker = results if which == "results" else exposures
    f = one(inspect_findings(replace(healthy(), **{which: maker(error=NOW - MINUTE)}), NOW), "R5")
    assert f.severity == "error" and which in f.evidence and "failed" in f.evidence


def test_r6_is_info_not_error():
    snap = replace(healthy(), results=results(arms((40, 12), (197, 69))), exposed=237)
    f = one(inspect_findings(snap, NOW), "R6")
    assert f.severity == "info" and "control" in f.evidence and "40 identities" in f.evidence


def test_r6_counts_an_arm_that_has_no_exposure_at_all():
    snap = replace(healthy(), results=results({"control": VariantStats(120, 30, 30)}), exposed=120)
    assert "treatment" in one(inspect_findings(snap, NOW), "R6").evidence


# ---- the R6 pace ---------------------------------------------------------------------------------


def test_eta_hours_is_the_time_the_average_rate_needs_for_the_rest():
    assert eta_hours(60, NOW - timedelta(hours=6), NOW) == 6.0  # 10 an hour, 60 to go
    assert eta_hours(30, NOW - timedelta(hours=3), NOW, target=100) == 7.0  # 10 an hour, 70 to go


def test_eta_hours_has_no_rate_without_exposures_or_elapsed_time():
    assert eta_hours(0, NOW - timedelta(hours=6), NOW) is None
    assert eta_hours(60, NOW, NOW) is None
    assert eta_hours(60, NOW + MINUTE, NOW) is None


@pytest.mark.parametrize("exposed", [120, 121, 400])
def test_eta_hours_is_zero_once_the_target_is_reached(exposed):
    assert eta_hours(exposed, NOW - timedelta(hours=6), NOW) == 0.0


def short_of_the_floor(minutes_ago: int, control=(25, 6), treatment=(35, 8)) -> Snapshot:
    snap = replace(healthy(), results=results(arms(control, treatment)), exposed=control[0] + treatment[0])
    return started(snap, minutes_ago)


def test_r6_says_when_the_target_arrives_at_the_average_rate():
    f = one(inspect_findings(short_of_the_floor(360), NOW), "R6")  # 60 identities in 6 hours: 60 more take 6 more
    assert "At the average rate so far, 120 exposed identities (where both arms usually reach 50) arrive in about 6.0 h." in f.evidence
    assert f.evidence.index("about 6.0 h") < f.evidence.index("data as of")  # the data stamp stays last


@pytest.mark.parametrize(("minutes_ago", "said"), [(3, "about 3 min."), (59, "about 59 min."), (60, "about 1.0 h.")])
def test_r6_pace_is_in_minutes_below_an_hour(minutes_ago, said):
    assert said in one(inspect_findings(short_of_the_floor(minutes_ago), NOW), "R6").evidence  # 60 identities in `minutes_ago`, as many again to go


def test_r6_pace_rounds_the_minutes_to_the_nearest():
    snap = short_of_the_floor(60, control=(30, 6), treatment=(40, 8))  # 70 identities in an hour: 50 more take 42.86 minutes
    assert "about 43 min." in one(inspect_findings(snap, NOW), "R6").evidence


def test_r6_pace_reads_the_judging_clock_not_the_snapshot_time():
    f = one(inspect_findings(short_of_the_floor(360), NOW + timedelta(hours=6)), "R6")  # the same 60 identities have had 12 hours: 5 an hour, 60 to go
    assert "about 12.0 h." in f.evidence


def test_r6_stays_without_a_pace_when_there_is_no_rate_or_the_target_is_reached():
    no_start = replace(short_of_the_floor(60), experiment=replace(healthy().experiment, started_at=None))
    reached = short_of_the_floor(60, control=(130, 3), treatment=(130, 4))  # 260 identities, too few conversions
    for snap in (no_start, reached):
        f = one(inspect_findings(snap, NOW), "R6")
        assert f.severity == "info" and "average rate" not in f.evidence


@pytest.mark.parametrize(
    ("variants", "p", "fires"),
    [(None, 0.0009, True), (None, 0.001, False), (arms((150, 40), (250, 70)), None, True), (arms((200, 40), (200, 40)), None, False)],
)
def test_r7_boundary(variants, p, fires):
    snap = replace(healthy(), results=results(variants, p=p))
    assert ("R7" in rules(inspect_findings(snap, NOW))) is fires


def test_r6_and_r7_say_nothing_while_the_results_are_unfinished():
    unfinished = results(arms((40, 12), (197, 69)), p=0.0009, as_of=None, requested=NOW - 5 * MINUTE)
    found = inspect_findings(replace(healthy(), results=unfinished), NOW)
    assert "R6" not in rules(found) and "R7" not in rules(found)  # a computation that has not finished says nothing


@pytest.mark.parametrize(("control", "treatment", "fires"), [(25, 65, False), (30, 70, True), (40, 100, True)])
def test_r7_recomputes_only_from_a_hundred_identities(control, treatment, fires):
    snap = replace(healthy(), results=results(arms((control, 5), (treatment, 12)), p=None))
    assert ("R7" in rules(inspect_findings(snap, NOW))) is fires


def test_r7_says_the_results_are_not_trustworthy():
    f = one(inspect_findings(replace(healthy(), results=results(p=0.0009)), NOW), "R7")
    assert f.severity == "error" and "0.0009" in f.evidence and "not" in f.fix.lower()


def test_r8_excluded_identities():
    f = one(inspect_findings(replace(healthy(), exposures=exposures(excluded=3)), NOW), "R8")
    assert f.severity == "warn" and "3 identities" in f.evidence


@pytest.mark.parametrize(("n", "said"), [(1, "1 identity was exposed"), (2, "2 identities were exposed")])
def test_r8_wording_follows_the_count(n, said):
    assert said in one(inspect_findings(replace(healthy(), exposures=exposures(excluded=n)), NOW), "R8").evidence


def test_count_rules_state_as_of():
    broken = {
        "R2": nothing_exposed(60),
        "R3": replace(healthy(), metric_events=("signup",)),
        "R4": replace(healthy(), results=results(arms((60, 0), (60, 0))), exposed=120),
        "R6": replace(healthy(), results=results(arms((40, 12), (197, 69))), exposed=237),
        "R7": replace(healthy(), results=results(p=0.0009)),
        "R8": replace(healthy(), exposures=exposures(excluded=3)),
    }
    for rule, snap in broken.items():
        assert "data as of 2026-11-26 11:58 UTC" in one(inspect_findings(snap, NOW), rule).evidence, rule


def test_r9_option_without_key():
    snap = replace(healthy(), options=(Option(6, "treatment", "treatment"), Option(9, None, "other")))
    f = one(inspect_findings(snap, NOW), "R9")
    assert f.severity == "error" and "9" in f.evidence and f.docs_items == (3,)


def test_findings_sorted():
    snap = replace(
        healthy(),
        connection=WarehouseConnection(1, "flagsmith", "pending_connection", None),
        options=(Option(9, None, "other"),),
        results=results(arms((40, 12), (197, 69))),
        exposures=exposures(excluded=3),
    )
    found = inspect_findings(snap, NOW)
    assert [(f.rule, f.severity) for f in found] == [("R1", "error"), ("R9", "error"), ("R8", "warn"), ("R6", "info")]


def test_findings_of_one_severity_are_ordered_by_rule():
    snap = replace(healthy(), options=(Option(9, None, "other"),), metric_events=("signup",))
    assert rules(inspect_findings(snap, NOW)) == ["R3", "R9"]


def test_r9_wording_follows_the_count():
    one_bad = replace(healthy(), options=(Option(9, None, "other"),))
    assert "option 9 of the flag has no key, so the platform does not count it." in one(inspect_findings(one_bad, NOW), "R9").evidence
    two_bad = replace(healthy(), options=(Option(9, None, "a"), Option(10, "", "b")))
    assert "options 9, 10 of the flag have no key, so the platform does not count them." in one(inspect_findings(two_bad, NOW), "R9").evidence


# ---- collecting the snapshot ---------------------------------------------------------------------


class KeyedSession(FakeSession):
    """Serves the fixtures whatever environment key the caller uses, and remembers the keys it was given."""

    def __init__(self, *fixtures, **kw):
        super().__init__(*fixtures, **kw)
        self.keys: list[str] = []

    def request(self, method, url, **kw):
        match = re.search(r"/environments/([^/]+)", url)
        if match:
            self.keys.append(match.group(1))
            url = url.replace(match.group(1), ENV_KEY)
        return super().request(method, url, **kw)


def api_over(*fixtures, base="http://localhost:8000", **kw):
    fake = KeyedSession(*fixtures)
    return FlagsmithApi(base, TOKEN, session=fake, **kw), fake


def test_collect_reads_one_experiment_end_to_end():
    api, _ = api_over(*FIXTURES, read_only=True)
    snap = collect_snapshot(api, ENV_KEY, None)
    assert (snap.experiment.id, snap.experiment.status) == (1, "running")
    assert snap.connection.status == "connected" and snap.events.names == ("$flag_exposure", "calc_done")
    assert snap.metric_events == ("calc_done",) and [o.key for o in snap.options] == ["treatment"]
    assert snap.results.as_of is not None and snap.exposures.as_of is not None
    assert snap.exposed == 142  # 68 + 74 new identities
    assert inspect_findings(snap, snap.taken_at) == []


def test_exposed_prefers_exposures_then_results_then_unknown():
    api, fake = api_over(*FIXTURES, read_only=True)
    assert collect_snapshot(api, ENV_KEY, 1).exposed == 142
    fake.respond("GET", f"/api/v1/environments/{ENV_KEY}/experiments/1/exposures/", 200, {"exposures": None})
    assert collect_snapshot(api, ENV_KEY, 1).exposed == 142  # results hold 68 + 74 too
    fake.respond("GET", f"/api/v1/environments/{ENV_KEY}/experiments/1/results/", 200, {"results": None})
    assert collect_snapshot(api, ENV_KEY, 1).exposed is None


def test_exposed_counts_finished_exposures_before_results():
    assert _exposed(results(arms((10, 1), (10, 1))), exposures({"control": 30, "treatment": 40})) == 70


def test_exposed_is_unknown_while_every_computation_is_unfinished():
    waiting = {"as_of": None, "requested": NOW - 5 * MINUTE}
    assert _exposed(results({}, **waiting), exposures({}, **waiting)) is None
    assert _exposed(results({}, **waiting), None) is None
    assert _exposed(None, exposures({}, **waiting)) is None
    assert _exposed(None, None) is None


def test_a_computation_that_has_not_finished_is_not_a_zero():
    api, fake = api_over(*FIXTURES, read_only=True)
    pending = {"exposures": {"as_of": None, "last_error_at": None, "refresh_requested_at": "2026-11-26T06:00:00Z", "payload": None, "is_final": False}}
    fake.respond("GET", f"/api/v1/environments/{ENV_KEY}/experiments/1/exposures/", 200, pending)
    assert collect_snapshot(api, ENV_KEY, 1).exposed == 142  # falls back to the finished results, not to 0


def test_collect_without_a_connection_leaves_events_unread():
    api, fake = api_over(*FIXTURES, read_only=True)
    fake.respond("GET", f"/api/v1/environments/{ENV_KEY}/warehouse-connections/", 200, [])
    snap = collect_snapshot(api, ENV_KEY, 1)
    assert snap.connection is None and snap.events is None
    assert "R1" in rules(inspect_findings(snap, snap.taken_at))
    reads = [c for c in fake.calls if c.url.endswith("/warehouse-connections/")]
    assert len(reads) == 1  # no connection: no second look for its event counters


def test_collect_survives_an_unreadable_name_list():
    api, fake = api_over(*FIXTURES, read_only=True)
    fake.respond("GET", f"/api/v1/environments/{ENV_KEY}/warehouse-connections/1/events/", 400, {"detail": "not ready"})
    assert collect_snapshot(api, ENV_KEY, 1).events is None


def test_collect_skips_a_metric_that_the_list_does_not_hold():
    api, fake = api_over(*FIXTURES, read_only=True)
    fake.respond("GET", f"/api/v1/environments/{ENV_KEY}/experiment-metrics/", 200, {"results": []})
    assert collect_snapshot(api, ENV_KEY, 1).metric_events == ()


def test_inspect_issues_only_get():
    api, fake = api_over(*FIXTURES, read_only=True)
    collect_snapshot(api, ENV_KEY, None)
    assert {c.method for c in fake.calls} == {"GET"}


def test_inspect_with_refresh_posts_exactly_two_refreshes():
    api, fake = api_over(*FIXTURES, "refresh_202", "refresh_exposures_202")
    collect_snapshot(api, ENV_KEY, 1, refresh=True)
    posts = [c.url for c in fake.calls if c.method != "GET"]
    assert [c.method for c in fake.calls if c.method != "GET"] == ["POST", "POST"]
    assert [u.rsplit("/experiments/", 1)[1] for u in posts] == ["1/results/refresh/", "1/exposures/refresh/"]


def test_refresh_throttled_still_reads():
    api, fake = api_over(*FIXTURES, "refresh_429")
    fake.respond("POST", f"/api/v1/environments/{ENV_KEY}/experiments/1/exposures/refresh/", 429)
    snap = collect_snapshot(api, ENV_KEY, 1, refresh=True)
    assert snap.results.as_of is not None
    assert "data as of" in one(inspect_findings(replace(snap, results=results(p=0.0009)), NOW), "R7").evidence


def test_inspect_accepts_remote_hosts():
    api, _ = api_over(*FIXTURES, base="https://flags.example.com", read_only=True)
    assert collect_snapshot(api, ENV_KEY, 1).experiment.id == 1


@pytest.mark.parametrize("base", ["https://flags.example.com", "https://api.flagsmith.com"])
def test_refresh_never_writes_to_a_remote_host(base):
    api, fake = api_over(*FIXTURES, "refresh_202", base=base)
    with pytest.raises(SafetyError):
        collect_snapshot(api, ENV_KEY, 1, refresh=True)
    assert {c.method for c in fake.calls} <= {"GET"}


def two_running(fake):
    body = fixture("experiment_list")["response"]
    body["results"].append(dict(body["results"][0], id=2))
    fake.respond("GET", f"/api/v1/environments/{ENV_KEY}/experiments/", 200, body)


def test_selection_prefers_the_only_running_experiment_and_refuses_to_guess():
    api, fake = api_over(*FIXTURES, read_only=True)
    two_running(fake)
    with pytest.raises(SelectionError, match="ids 1, 2"):
        collect_snapshot(api, ENV_KEY, None)
    assert collect_snapshot(api, ENV_KEY, 1).experiment.id == 1
    fake.respond("GET", f"/api/v1/environments/{ENV_KEY}/experiments/", 200, {"results": []})
    with pytest.raises(SelectionError, match="no experiment"):
        collect_snapshot(api, ENV_KEY, None)


def test_selection_takes_the_only_experiment_when_none_is_running():
    api, fake = api_over(*FIXTURES, read_only=True)
    body = fixture("experiment_list")["response"]
    body["results"][0]["status"] = "completed"
    fake.respond("GET", f"/api/v1/environments/{ENV_KEY}/experiments/", 200, body)
    assert collect_snapshot(api, ENV_KEY, None).experiment.id == 1


def test_selection_leaves_out_an_experiment_that_is_not_running():
    api, fake = api_over(*FIXTURES, read_only=True)
    body = fixture("experiment_list")["response"]
    body["results"].append(dict(body["results"][0], id=2, status="completed"))
    fake.respond("GET", f"/api/v1/environments/{ENV_KEY}/experiments/", 200, body)
    assert collect_snapshot(api, ENV_KEY, None).experiment.id == 1


def test_selection_among_several_that_are_not_running_says_so():
    api, fake = api_over(*FIXTURES, read_only=True)
    body = fixture("experiment_list")["response"]
    body["results"][0]["status"] = "completed"
    body["results"].append(dict(body["results"][0], id=2))
    fake.respond("GET", f"/api/v1/environments/{ENV_KEY}/experiments/", 200, body)
    with pytest.raises(SelectionError, match=r"no experiment is running and there are several \(ids 1, 2\)"):
        collect_snapshot(api, ENV_KEY, None)
    two_running(fake)
    with pytest.raises(SelectionError, match=r"several experiments are running \(ids 1, 2\)"):
        collect_snapshot(api, ENV_KEY, None)


def test_selection_reads_the_chosen_experiment_in_full():
    api, _ = api_over(*FIXTURES, read_only=True)
    chosen = collect_snapshot(api, ENV_KEY, None).experiment
    assert chosen == api.get_experiment(ENV_KEY, 1) and chosen.shares  # the list leaves the rollout shares out


# ---- the command ---------------------------------------------------------------------------------


def run_inspect(*argv, fixtures=FIXTURES, env=None, session=None, factory=None):
    fake = session or KeyedSession(*fixtures)
    seen = []

    def api_factory(base, token, **kw):
        seen.append((base, token, kw))
        return FlagsmithApi(base, token, session=fake, **kw)

    out, err = io.StringIO(), io.StringIO()
    environment = {"EXPCHECK_TOKEN": TOKEN, "EXPCHECK_ENVIRONMENT": KEY} if env is None else env
    code = main(["inspect", *argv], api_factory=factory or api_factory, env=environment, out=out, err=err)
    return code, out.getvalue(), err.getvalue(), fake, seen


def test_cli_inspect_environment_from_env():
    _, _, _, fake, _ = run_inspect()
    assert set(fake.keys) == {KEY}
    _, _, _, fake, _ = run_inspect("--environment", "flagkey")
    assert set(fake.keys) == {"flagkey"}  # the flag wins
    code, out, err, fake, _ = run_inspect(env={"EXPCHECK_TOKEN": TOKEN})
    assert code == 2 and fake.calls == [] and "--environment" in err and "EXPCHECK_ENVIRONMENT" in err and out == ""


def test_cli_inspect_needs_the_token():
    code, _, err, fake, _ = run_inspect(env={"EXPCHECK_ENVIRONMENT": KEY})
    assert code == 2 and fake.calls == [] and "EXPCHECK_TOKEN" in err


def test_cli_inspect_reads_with_a_read_only_client_unless_refreshing():
    _, _, _, _, seen = run_inspect()
    assert seen[0][2]["read_only"] is True
    _, _, _, _, seen = run_inspect("--refresh", fixtures=(*FIXTURES, "refresh_202", "refresh_exposures_202"))
    assert seen[0][2]["read_only"] is False


def test_cli_inspect_sends_the_right_auth_scheme():
    _, _, _, fake, _ = run_inspect("--server", "http://localhost:8000")
    assert fake.calls[0].headers["Authorization"] == f"Token {TOKEN}"
    _, _, _, fake, _ = run_inspect("--server", "https://api.flagsmith.com")
    assert fake.calls[0].headers["Authorization"] == f"Api-Key {TOKEN}"
    _, _, _, fake, _ = run_inspect("--server", "https://flags.example.com", "--api-key")
    assert fake.calls[0].headers["Authorization"] == f"Api-Key {TOKEN}"


def test_cli_inspect_server_comes_from_the_flag_then_the_environment():
    _, _, _, _, seen = run_inspect()
    assert seen[0][0] == "http://localhost:8000"
    _, _, _, _, seen = run_inspect(env={"EXPCHECK_TOKEN": TOKEN, "EXPCHECK_ENVIRONMENT": KEY, "EXPCHECK_SERVER": "http://envhost:9000/"})
    assert seen[0][0] == "http://envhost:9000"
    _, _, _, _, seen = run_inspect("--server", "http://flaghost:1")
    assert seen[0][0] == "http://flaghost:1"
    _, _, _, _, seen = run_inspect("--server", "http://flaghost:1", env={"EXPCHECK_TOKEN": TOKEN, "EXPCHECK_ENVIRONMENT": KEY, "EXPCHECK_SERVER": "http://envhost:9000"})
    assert seen[0][0] == "http://flaghost:1"  # the flag beats the environment


def test_inspect_output_never_contains_environment_key():
    for argv in ((), ("--json",)):
        code, out, err, _, _ = run_inspect(*argv)
        assert code == 0 and out and KEY not in out + err and TOKEN not in out + err


def test_inspect_json_has_the_findings_and_the_exit_code():
    fake = KeyedSession(*FIXTURES)
    fake.respond("GET", f"/api/v1/environments/{ENV_KEY}/experiments/1/results/", 200, fixture("results_below_floor")["response"])
    code, out, _, _, _ = run_inspect("--json", session=fake)
    data = json.loads(out)
    assert code == 0 and data["version"] == 1 and data["exit_code"] == 0
    assert [f["rule"] for f in data["findings"]] == ["R6"] and data["findings"][0]["severity"] == "info"
    assert data["summary"] == {"errors": 0, "warnings": 0, "info": 1}
    assert data["experiment"]["id"] == 1 and data["flagsmith_version"] == "2.295.2"


def test_inspect_table_is_plain_ascii_and_names_the_experiment():
    code, out, _, _, _ = run_inspect()
    assert code == 0 and out.isascii()
    assert "experiment 1" in out and "expcheck_spike_exp" in out and "no findings" in out and "exit 0" in out


def test_inspect_table_shows_a_finding_with_its_fix_and_docs():
    fake = KeyedSession(*FIXTURES)
    fake.respond("GET", f"/api/v1/environments/{ENV_KEY}/warehouse-connections/", 200, [])
    code, out, _, _, _ = run_inspect(session=fake)
    assert code == 1 and "ERROR R1" in out and "Connect a warehouse" in out and "troubleshooting item 1" in out and "exit 1" in out


@pytest.mark.parametrize("failure", ["401", "connection"])
def test_inspect_failure_output_hides_environment_key(failure):
    fake = KeyedSession()
    if failure == "401":
        fake.respond("GET", f"/api/v1/environments/{ENV_KEY}/experiments/", 401, {"detail": f"bad token {TOKEN} for {KEY}"})
    else:
        fake.fail_with(requests.ConnectionError(f"HTTPConnectionPool(host='stub.example', port=8000): url /api/v1/environments/{KEY}/experiments/"))
    code, out, err, _, _ = run_inspect("--server", "http://stub.example:8000", session=fake)
    shown = out + err
    assert code == 2 and KEY not in shown and TOKEN not in shown and "stub.example" not in shown and "Traceback" not in shown
    assert "could not read" in err


def test_inspect_hides_secrets_in_a_read_failure_and_in_a_refusal():
    def breaks(*_args, **_kw):
        raise AdapterMismatch(f"boom {TOKEN} {KEY}", 500)

    code, out, err, _, _ = run_inspect(factory=breaks)
    assert code == 2 and "boom *** *** (HTTP 500)" in err and TOKEN not in out + err and KEY not in out + err
    code, out, err, _, _ = run_inspect("--refresh", "--server", f"http://{KEY}-{TOKEN}.example")
    assert code == 2 and "refused" in err and "***-***.example" in err and TOKEN not in out + err and KEY not in out + err


def test_inspect_requires_experiment_when_several_running():
    fake = KeyedSession(*FIXTURES)
    two_running(fake)
    code, out, err, _, _ = run_inspect(session=fake)
    assert code == 2 and "ids 1, 2" in err and "--experiment" in err and out == ""
    code, _, _, _, _ = run_inspect("--experiment", "1", session=fake)
    assert code == 0


def test_cli_inspect_finds_a_silent_experiment_with_the_real_clock():
    fake = KeyedSession(*FIXTURES)
    experiment = fixture("experiment_get")["response"]
    experiment["started_at"] = (datetime.now(timezone.utc) - 30 * MINUTE).isoformat()  # the fixtures are fixed in the past
    fake.respond("GET", f"/api/v1/environments/{ENV_KEY}/experiments/1/", 200, experiment)
    nobody = fixture("exposures_after")["response"]
    nobody["exposures"]["payload"]["timeseries"]["points"] = []
    fake.respond("GET", f"/api/v1/environments/{ENV_KEY}/experiments/1/exposures/", 200, nobody)
    code, out, _, _, _ = run_inspect(session=fake)
    assert code == 1 and "ERROR R2" in out and "running for 30 minutes and no identity" in out


def test_cli_inspect_exit_codes():
    fake = KeyedSession(*FIXTURES)
    fake.respond("GET", f"/api/v1/environments/{ENV_KEY}/warehouse-connections/", 200, [])
    assert run_inspect(session=fake)[0] == 1  # R1
    fake = KeyedSession(*FIXTURES)
    fake.respond("GET", f"/api/v1/environments/{ENV_KEY}/experiments/1/results/", 200, fixture("results_below_floor")["response"])
    assert run_inspect(session=fake)[0] == 0  # only R6
    assert run_inspect(fixtures=())[0] == 2  # every route answers 404: the adapter does not recognise it


def test_inspect_refresh_on_a_remote_host_is_refused_before_any_write():
    code, _, err, fake, _ = run_inspect("--refresh", "--server", "https://api.flagsmith.com", fixtures=(*FIXTURES, "refresh_202"))
    assert code == 2 and "refused" in err and fake.calls == []  # refused before even the first read


def test_inspect_refresh_on_another_host_needs_that_host_named():
    refresh = (*FIXTURES, "refresh_202", "refresh_exposures_202")
    code, _, err, fake, _ = run_inspect("--refresh", "--server", "http://flags.example.com:8000", fixtures=refresh)
    assert code == 2 and "--allow-remote flags.example.com" in err and fake.calls == []
    code, _, _, fake, seen = run_inspect("--refresh", "--server", "http://flags.example.com:8000", "--allow-remote", "flags.example.com", fixtures=refresh)
    assert code == 0 and [c.method for c in fake.calls].count("POST") == 2 and seen[0][2]["allow_remote"] == ("flags.example.com",)


def test_inspect_strips_the_pasted_token_and_environment_key():
    _, _, _, fake, _ = run_inspect(env={"EXPCHECK_TOKEN": f" {TOKEN}\n", "EXPCHECK_ENVIRONMENT": f"{KEY}\n"})
    assert fake.calls[0].headers["Authorization"] == f"Token {TOKEN}" and set(fake.keys) == {KEY}


def test_inspect_output_hides_secrets_that_appear_in_the_server_name():
    code, out, err, _, _ = run_inspect("--server", f"http://{KEY}-{TOKEN}.example")
    assert code == 0 and KEY not in out + err and TOKEN not in out + err and "http://***-***.example" in out
    code, out, err, _, _ = run_inspect("--server", f"http://{KEY}-{TOKEN}.example", "--json")
    assert code == 0 and KEY not in out + err and TOKEN not in out + err


def test_inspect_refresh_tells_the_user_to_read_again():
    code, _, err, _, _ = run_inspect("--refresh", fixtures=(*FIXTURES, "refresh_202", "refresh_exposures_202"))
    assert code == 0 and "run inspect again" in err


def test_inspect_refresh_note_says_what_the_platform_answered():
    fake = KeyedSession(*FIXTURES, "refresh_202")
    fake.respond("POST", f"/api/v1/environments/{ENV_KEY}/experiments/1/exposures/refresh/", 429)
    code, _, err, _, _ = run_inspect("--refresh", session=fake)
    assert code == 0 and "results requested" in err and "exposures throttled" in err


def test_inspect_refresh_note_names_a_refusal():
    fake = KeyedSession(*FIXTURES)
    for route in ("results", "exposures"):
        fake.respond("POST", f"/api/v1/environments/{ENV_KEY}/experiments/1/{route}/refresh/", 400)
    code, _, err, _, _ = run_inspect("--refresh", session=fake)
    assert code == 0 and "results refused (the experiment is not running" in err and "exposures refused" in err


@pytest.mark.parametrize(("status", "hint"), [(401, "EXPCHECK_TOKEN"), (403, "environment admin"), (404, "--environment"), (500, "REST shape")])
def test_inspect_failure_hint_matches_the_status(status, hint):
    fake = KeyedSession()
    fake.respond("GET", f"/api/v1/environments/{ENV_KEY}/experiments/", status, {"detail": "x"})
    code, out, err, _, _ = run_inspect(session=fake)
    assert code == 2 and hint in err and out == ""


def test_inspect_failure_hint_for_a_lost_connection():
    fake = KeyedSession()
    fake.fail_with(requests.ConnectionError("down"))
    code, out, err, _, _ = run_inspect(session=fake)
    assert code == 2 and "Check --server" in err and out == ""


def test_inspect_arguments_are_validated():
    with pytest.raises(SystemExit):
        run_inspect("--experiment", "abc")
    with pytest.raises(SystemExit):
        run_inspect("--experiment", "0")
    with pytest.raises(SystemExit):
        run_inspect("--experiment", "١")  # an Arabic-Indic digit one: str.isdigit() accepts it, a Flagsmith id never has it


# ---- the renderers -------------------------------------------------------------------------------


def finding(severity, rule="R6", evidence="e", fix="f", docs=()):
    return Finding(rule, severity, evidence, fix, docs)


def table(snap, findings=(), server="http://localhost:8000", version=TESTED_SERVER_VERSION, secrets=()):
    return render_inspect(snap, list(findings), server, version, secrets)


def test_inspect_exit_code_is_one_only_for_an_error():
    assert inspect_exit_code([]) == 0
    assert inspect_exit_code([finding("warn"), finding("info")]) == 0
    assert inspect_exit_code([finding("info"), finding("error")]) == 1


def test_render_inspect_header_and_footer():
    assert table(healthy()).splitlines() == [
        f"server http://localhost:8000   flagsmith {TESTED_SERVER_VERSION}",
        "experiment 4 exp   running since 2026-11-26 10:00 UTC",
        "warehouse connected   events 511   exposed 400   data as of 2026-11-26 11:58 UTC",
        " no findings (rules R1 to R9 checked)",
        "result: errors 0, warnings 0, notes 0   exit 0",
    ]


def test_render_inspect_says_unknown_instead_of_zero():
    snap = replace(healthy(), connection=None, events=None, exposed=None, results=None, exposures=None)
    snap = replace(snap, experiment=replace(snap.experiment, started_at=None))
    lines = table(snap, version=None).splitlines()
    assert lines[:3] == ["server http://localhost:8000   flagsmith unknown", "experiment 4 exp   running", "warehouse none   exposed unknown"]


def test_render_inspect_warns_about_an_untested_server_version():
    assert f"flagsmith 2.0.0 (expcheck was tested against {TESTED_SERVER_VERSION})" in table(healthy(), version="2.0.0")


def test_data_as_of_is_the_older_of_the_two_computations():
    older_results = replace(healthy(), results=results(as_of=NOW - 30 * MINUTE), exposures=exposures(as_of=NOW - 5 * MINUTE))
    assert table(older_results).splitlines()[2].endswith("data as of 2026-11-26 11:30 UTC")
    older_exposures = replace(healthy(), results=results(as_of=NOW - 5 * MINUTE), exposures=exposures(as_of=NOW - 30 * MINUTE))
    assert table(older_exposures).splitlines()[2].endswith("data as of 2026-11-26 11:30 UTC")
    assert table(replace(healthy(), results=None)).splitlines()[2].endswith("data as of 2026-11-26 11:58 UTC")  # one is enough
    assert "data as of" not in table(replace(healthy(), results=results(as_of=None), exposures=None))
    unfinished = results(as_of=None, requested=NOW - 5 * MINUTE)  # a computation still running is not a data age
    assert table(replace(healthy(), results=unfinished)).splitlines()[2].endswith("data as of 2026-11-26 11:58 UTC")


def test_render_inspect_wraps_a_finding_under_its_label_and_counts_by_severity():
    long = Finding("R4", "error", "word " * 40, "fix " * 5, (1, 6))
    lines = table(healthy(), [long, finding("warn", "R8"), finding("info", "R6")]).splitlines()[3:]
    label = " ERROR R4  "
    assert lines[0].startswith(label + "word word")
    docs = lines.index(" " * len(label) + "(docs: run-an-experiment, troubleshooting items 1 and 6)")
    assert docs == 4 and all(line.startswith(" " * len(label)) for line in lines[1:docs + 1]) and max(map(len, lines[:docs])) <= len(label) + 80
    pad = " " * len(label)
    assert lines[docs + 1 :] == [" WARN  R8  e", pad + "f", " INFO  R6  e", pad + "f", "result: errors 1, warnings 1, notes 1   exit 1"]


def test_render_inspect_is_ascii_whatever_the_names_are():
    snap = replace(healthy(), experiment=replace(healthy().experiment, name="exp é—"))
    assert table(snap, [finding("info", evidence="café")]).isascii()


def test_render_removes_secrets_from_the_table_and_the_json():
    bad = Finding("R3", "warn", f"saw {TOKEN} and {KEY}", f"fix {KEY}", ())
    snap = replace(healthy(), experiment=replace(healthy().experiment, name=f"name {KEY}"))
    secrets = [TOKEN, KEY]
    text = table(snap, [bad], server=f"http://{KEY}.example", version=f"v-{TOKEN}", secrets=secrets)
    data = render_inspect_json(snap, [bad], f"http://{KEY}.example", f"v-{TOKEN}", secrets)
    for shown in (text, data):
        assert TOKEN not in shown and KEY not in shown and "***" in shown
    assert table(snap, [bad], secrets=()).count(KEY) >= 3  # the test is not vacuous: without secrets they show


def test_render_inspect_json_fields():
    snap = replace(healthy(), refresh={"results": 202, "exposures": 429})
    data = json.loads(render_inspect_json(snap, [finding("warn", "R8", docs=(2,))], "http://localhost:8000", "2.295.2"))
    assert data == {
        "version": 1,
        "server": "http://localhost:8000",
        "flagsmith_version": "2.295.2",
        "experiment": {"id": 4, "name": "exp", "status": "running", "started_at": "2026-11-26T10:00:00+00:00", "exposed": 400, "data_as_of": "2026-11-26T11:58:00+00:00"},
        "warehouse": {"status": "connected", "events": 511},
        "findings": [{"rule": "R8", "severity": "warn", "evidence": "e", "fix": "f", "docs_items": [2]}],
        "summary": {"errors": 0, "warnings": 1, "info": 0},
        "refresh": {"results": 202, "exposures": 429},
        "exit_code": 0,
    }  # fmt: skip


def test_render_inspect_json_uses_null_for_what_is_unknown():
    snap = replace(healthy(), connection=None, events=None, exposed=None, results=None, exposures=None)
    snap = replace(snap, experiment=replace(snap.experiment, started_at=None))
    data = json.loads(render_inspect_json(snap, [], "s", None))
    assert data["warehouse"] == {"status": None, "events": None} and data["flagsmith_version"] is None
    assert data["experiment"] == {"id": 4, "name": "exp", "status": "running", "started_at": None, "exposed": None, "data_as_of": None}
    assert data["findings"] == [] and data["refresh"] == {} and data["summary"] == {"errors": 0, "warnings": 0, "info": 0}
    assert json.loads(render_inspect_json(snap, [finding("error")], "s", None))["exit_code"] == 1
