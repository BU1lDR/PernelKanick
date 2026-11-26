"""Hop diagnosis: each test breaks one fact in a passing run and expects one named cause."""

from __future__ import annotations

import dataclasses
import inspect
from datetime import timedelta

import pytest

from expcheck.api import Option, WarehouseConnection, WarehouseEvents
from expcheck.diagnose import CAUSES, DEPENDS_ON, HOPS, evaluate_hops
from expcheck.scenario import CanaryResult, EvalResult, Observation
from expcheck.stats import Inference, VariantStats
from tests.unit.fakes import CLEAN_INFERENCE, CLEAN_SRM_P, NAMES, T0
from tests.unit.helpers import clean_ledger, clean_observation

TABLE_CAUSES = (
    "instance_unreachable token_rejected experiments_route_missing no_warehouse_connection warehouse_not_connected "
    "option_without_key experiment_not_running key_rejected evaluation_failed not_enrolled events_url_unreachable "
    "events_rejected events_missing events_duplicated event_name_case event_name_near_miss event_name_absent "
    "task_processor_stalled compute_error refresh_throttled conversions_not_attributed counts_mismatch "
    "identities_excluded below_floor stats_mismatch stats_undefined"
).split()


def evaluate(ledger=None, **changes):
    ledger = ledger or clean_ledger()
    return evaluate_hops(ledger, dataclasses.replace(clean_observation(ledger), **changes))


def result(results, name):
    return next(r for r in results if r.name == name)


def assert_fail(results, name, cause):
    r = result(results, name)
    assert (r.status, r.cause) == ("FAIL", cause), r
    assert r.fix == CAUSES[cause].fix and r.docs_items == CAUSES[cause].docs_items
    return r


def assert_skip_with_cause(results, name, cause):
    r = result(results, name)
    assert (r.status, r.cause) == ("SKIP", cause), r
    return r


def assert_blocked(results, names, by):
    for name in names:
        r = result(results, name)
        assert (r.status, r.detail, r.cause, r.fix) == ("SKIP", f"blocked by {by}", None, None), r


def computation(which):
    return getattr(clean_observation(), which)


# ---- the passing run ------------------------------------------------------------------------


def test_clean_observation_passes_every_hop():
    assert [r.status for r in evaluate()] == ["PASS"] * 9


def test_evaluate_returns_one_result_per_hop():
    results = evaluate()
    assert [r.name for r in results] == list(HOPS)
    assert [r.hop for r in results] == list(range(1, 10))


def test_pass_details_follow_the_mock_output():
    details = {r.name: r.detail for r in evaluate()}
    assert details == {
        "instance": "API reachable, token valid, server 2.295.2",
        "warehouse": "connected (flagsmith_database)",
        "setup": "option keys ok, metric calc_done, experiment running",
        "evaluation": "400/400 identities enrolled (control 203, treatment 197)",
        "transport": "sent 400 exposures + 110 conversions + 1 canary, warehouse saw 511, canary rejected=0",
        "metric-name": "calc_done present",
        "compute": "as_of advanced in 4.1 s",
        "attribution": "control 203/41, treatment 197/69: matches ledger",
        "stats": "lift +73.4% (+15.5% to +131.3%, excludes zero), chance to win 99.4%: matches the recomputation",
    }


def test_hops_and_dependencies_are_pinned():
    assert HOPS == ("instance", "warehouse", "setup", "evaluation", "transport", "metric-name", "compute", "attribution", "stats")
    assert DEPENDS_ON == {2: (1,), 3: (2,), 4: (3,), 5: (4,), 6: (5,), 7: (3,), 8: (6, 7), 9: (8,)}


# ---- hop 1: instance ------------------------------------------------------------------------


def test_instance_unreachable():
    results = evaluate(instance_status=None, instance_error="ConnectionError")
    r = assert_fail(results, "instance", "instance_unreachable")
    assert "ConnectionError" in r.detail
    assert_blocked(results, HOPS[1:], "instance")


@pytest.mark.parametrize("status", [401, 403])
def test_token_rejected(status):
    r = assert_fail(evaluate(instance_status=status), "instance", "token_rejected")
    assert str(status) in r.detail


def test_experiments_route_missing():
    assert_fail(evaluate(instance_status=404), "instance", "experiments_route_missing")


def test_a_server_error_is_its_own_cause():
    r = assert_fail(evaluate(instance_status=500), "instance", "instance_error")
    assert "500" in r.detail


def test_nothing_observed_is_all_skip_never_pass():
    results = evaluate_hops(None, Observation())
    assert [r.status for r in results] == ["SKIP"] * 9
    assert result(results, "instance").detail == "not observed"


# ---- hop 2: warehouse -----------------------------------------------------------------------


def test_no_warehouse_connection():
    results = evaluate(connection=None)
    r = assert_fail(results, "warehouse", "no_warehouse_connection")
    assert r.docs_items == (1,)
    assert_blocked(results, HOPS[2:], "warehouse")


def test_warehouse_not_connected():
    r = assert_fail(
        evaluate(connection=WarehouseConnection(4, "postgres", "pending_connection", "flagsmith_database")),
        "warehouse",
        "warehouse_not_connected",
    )
    assert "pending_connection" in r.detail


def test_an_aborted_run_says_what_it_could_not_observe():
    results = evaluate(connection=None, fatal_error="HTTPError: 403 on warehouse-connections")
    r = result(results, "warehouse")
    assert (r.status, r.cause) == ("SKIP", None)
    assert r.detail == "not observed: HTTPError: 403 on warehouse-connections"
    assert_blocked(results, HOPS[2:], "warehouse")  # one blocker, named once


# ---- hop 3: setup ---------------------------------------------------------------------------


def test_option_without_key():
    results = evaluate(options=(Option(6, None, "treatment"),))
    r = assert_fail(results, "setup", "option_without_key")
    assert r.docs_items == (3,)


def test_an_empty_option_key_counts_as_missing():
    assert_fail(evaluate(options=(Option(6, "", "treatment"),)), "setup", "option_without_key")


def test_experiment_not_running():
    results = evaluate(experiment_status="created")
    r = assert_fail(results, "setup", "experiment_not_running")
    assert "created" in r.detail
    assert_blocked(results, HOPS[3:], "setup")  # hops 4 to 9, hop 7 included


def test_a_metric_that_was_not_read_back_is_not_observed():
    r = result(evaluate(metric=None), "setup")
    assert (r.status, r.detail) == ("SKIP", "not observed")


def test_options_that_were_not_read_back_are_not_observed():
    results = evaluate(options=())
    r = result(results, "setup")
    assert (r.status, r.detail) == ("SKIP", "not observed")
    assert_blocked(results, HOPS[3:], "setup")


# ---- hop 4: evaluation ----------------------------------------------------------------------


def failing(status):
    return EvalResult(None, False, "FlagsmithAPIError: Unable to get valid response", status)


def test_key_rejected_at_evaluation():
    evaluations = {i: failing(401) for i in clean_observation().evaluations}
    results = evaluate(evaluations=evaluations)
    r = assert_fail(results, "evaluation", "key_rejected")
    assert "401" in r.detail and "400/400" in r.detail
    assert_blocked(results, ("transport", "metric-name", "attribution", "stats"), "evaluation")
    assert result(results, "compute").status == "PASS"  # hop 7 depends on the setup only


def test_evaluation_failed_without_status():
    evaluations = {i: failing(None) for i in clean_observation().evaluations}
    r = assert_fail(evaluate(evaluations=evaluations), "evaluation", "evaluation_failed")
    assert "Unable to get valid response" in r.detail


def test_a_rejected_key_outranks_other_errors():
    evaluations = dict(clean_observation().evaluations)
    ids = list(evaluations)
    evaluations[ids[0]] = failing(None)
    evaluations[ids[1]] = failing(403)
    assert_fail(evaluate(evaluations=evaluations), "evaluation", "key_rejected")


def test_partial_enrolment():
    evaluations = dict(clean_observation().evaluations)
    for identifier in list(evaluations)[:10]:
        evaluations[identifier] = EvalResult(None, False)
    r = assert_fail(evaluate(evaluations=evaluations), "evaluation", "not_enrolled")
    assert "390/400" in r.detail
    assert r.docs_items == (2, 4)


def test_inside_the_experiment_without_a_variant_is_not_enrolled():
    evaluations = dict(clean_observation().evaluations)
    evaluations[next(iter(evaluations))] = EvalResult(None, True)  # flag disabled or option without key
    r = assert_fail(evaluate(evaluations=evaluations), "evaluation", "not_enrolled")
    assert "399/400" in r.detail and "no variant" in r.detail


def test_nobody_enrolled_leaves_no_ledger():
    obs = clean_observation()
    obs = dataclasses.replace(obs, evaluations={i: EvalResult(None, False) for i in obs.evaluations})
    results = evaluate_hops(None, obs)
    assert "0/400" in assert_fail(results, "evaluation", "not_enrolled").detail
    assert_blocked(results, ("transport", "metric-name", "attribution", "stats"), "evaluation")


# ---- hop 5: transport -----------------------------------------------------------------------


def test_transport_events_url_unreachable():
    results = evaluate(canary=CanaryResult(None, None, (), "ConnectionError"))
    r = assert_fail(results, "transport", "events_url_unreachable")
    assert "ConnectionError" in r.detail
    assert_blocked(results, ("metric-name", "attribution", "stats"), "transport")


@pytest.mark.parametrize("status", [404, 500])
def test_transport_events_endpoint_failing(status):
    r = assert_fail(evaluate(canary=CanaryResult(status, None, ("detail",), None)), "transport", "events_url_unreachable")
    assert str(status) in r.detail


@pytest.mark.parametrize("status", [401, 403])
def test_transport_canary_key_rejected(status):
    r = assert_fail(evaluate(canary=CanaryResult(status, None, ("invalid key",), None)), "transport", "key_rejected")
    assert str(status) in r.detail


def test_transport_events_rejected():
    canary = CanaryResult(202, 0, ("timestamp too old",), None)
    r = assert_fail(evaluate(canary=canary), "transport", "events_rejected")
    assert "timestamp too old" in r.detail
    assert r.docs_items == (7,)


def test_transport_events_rejected_with_http_400():
    r = assert_fail(evaluate(canary=CanaryResult(400, None, ("no valid events",), None)), "transport", "events_rejected")
    assert "no valid events" in r.detail


def test_transport_events_missing():
    r = assert_fail(
        evaluate(events=WarehouseEvents(300, NAMES), events_retry=WarehouseEvents(0, ())), "transport", "events_missing"
    )
    assert "511" in r.detail and "saw 0" in r.detail
    assert r.docs_items == (5,)


def test_transport_retry_read_wins():
    results = evaluate(events=WarehouseEvents(300, NAMES), events_retry=WarehouseEvents(511, ()))
    assert result(results, "transport").status == "PASS"
    assert result(results, "metric-name").status == "PASS"  # the names come from the first read


def test_transport_events_duplicated():
    r = assert_fail(evaluate(events=WarehouseEvents(600, NAMES)), "transport", "events_duplicated")
    assert "600" in r.detail


def test_a_canary_the_server_took_is_part_of_the_expected_total():
    results = evaluate(events=WarehouseEvents(510, NAMES))  # 400 exposures + 110 conversions, canary missing
    assert_fail(results, "transport", "events_missing")


def test_transport_without_a_ledger_is_not_observed():
    r = result(evaluate_hops(None, clean_observation()), "transport")
    assert (r.status, r.detail) == ("SKIP", "not observed")


# ---- hop 6: metric name ---------------------------------------------------------------------


def test_metric_name_case():
    metric = dataclasses.replace(clean_observation().metric, event="Calc_Done")
    r = assert_fail(evaluate(metric=metric), "metric-name", "event_name_case")
    assert 'metric listens for "Calc_Done"; warehouse has "calc_done" (511 events)' == r.detail
    assert r.docs_items == (6,)


def test_metric_name_near_miss():
    r = assert_fail(
        evaluate(events=WarehouseEvents(511, ("$flag_exposure", "calc-done", "expcheck_canary"))),
        "metric-name",
        "event_name_near_miss",
    )
    assert '"calc-done"' in r.detail


def test_metric_name_absent():
    r = assert_fail(evaluate(events=WarehouseEvents(511, ("$flag_exposure",))), "metric-name", "event_name_absent")
    assert '"calc_done"' in r.detail


def test_our_own_event_names_are_never_suggested():
    metric = dataclasses.replace(clean_observation().metric, event="expcheck_canry")
    assert_fail(evaluate(metric=metric), "metric-name", "event_name_absent")


def test_the_platforms_own_event_is_never_suggested():
    metric = dataclasses.replace(clean_observation().metric, event="flag_exposure")  # one character from "$flag_exposure"
    assert_fail(evaluate(metric=metric), "metric-name", "event_name_absent")


def test_metric_name_without_any_names_is_absent():
    assert_fail(evaluate(events=WarehouseEvents(511, ())), "metric-name", "event_name_absent")


# ---- hop 7: compute -------------------------------------------------------------------------


@pytest.mark.parametrize("which", ["results", "exposures"])
def test_compute_stalled(which):
    results = evaluate(**{which: dataclasses.replace(computation(which), as_of=None)})
    r = assert_fail(results, "compute", "task_processor_stalled")
    other = "exposures" if which == "results" else "results"
    assert which in r.detail and other not in r.detail
    assert_blocked(results, ("attribution", "stats"), "compute")


@pytest.mark.parametrize("which", ["results", "exposures"])
def test_an_as_of_older_than_the_refresh_is_a_stall(which):
    stale = dataclasses.replace(computation(which), as_of=T0 - timedelta(seconds=1))
    assert_fail(evaluate(**{which: stale}), "compute", "task_processor_stalled")


def test_both_computations_stalled_are_both_named():
    r = assert_fail(
        evaluate(
            results=dataclasses.replace(computation("results"), as_of=None),
            exposures=dataclasses.replace(computation("exposures"), as_of=None),
        ),
        "compute",
        "task_processor_stalled",
    )
    assert "results and exposures" in r.detail


@pytest.mark.parametrize("which", ["results", "exposures"])
def test_a_computation_that_never_appeared_is_a_stall(which):
    assert_fail(evaluate(**{which: None}), "compute", "task_processor_stalled")


@pytest.mark.parametrize("which", ["results", "exposures"])
def test_compute_error(which):
    errored = dataclasses.replace(computation(which), last_error_at=T0)
    r = assert_fail(evaluate(**{which: errored}), "compute", "compute_error")
    assert which in r.detail


@pytest.mark.parametrize("which", ["results", "exposures"])
def test_an_error_is_not_mistaken_for_a_stall(which):
    errored = dataclasses.replace(computation(which), as_of=None, last_error_at=T0)
    assert_fail(evaluate(**{which: errored}), "compute", "compute_error")


@pytest.mark.parametrize("which", ["results", "exposures"])
def test_refresh_throttled_is_skip(which):
    results = evaluate(**{f"{which}_refresh_status": 429})
    r = assert_skip_with_cause(results, "compute", "refresh_throttled")
    assert r.fix == CAUSES["refresh_throttled"].fix
    assert_blocked(results, ("attribution", "stats"), "compute")


def test_a_throttle_does_not_hide_a_real_error():
    results = evaluate(results_refresh_status=429, exposures=dataclasses.replace(computation("exposures"), last_error_at=T0))
    assert_fail(results, "compute", "compute_error")


@pytest.mark.parametrize("which", ["results", "exposures"])
def test_a_refused_refresh_is_a_compute_error(which):
    r = assert_fail(evaluate(**{f"{which}_refresh_status": 400}), "compute", "compute_error")
    assert which in r.detail and "400" in r.detail


def test_an_abort_while_polling_is_not_a_stall():
    results = evaluate(results=None, fatal_error="ConnectionError: gone")
    r = result(results, "compute")
    assert (r.status, r.cause) == ("SKIP", None)
    assert r.detail == "not observed: ConnectionError: gone"


# ---- hop 8: attribution ---------------------------------------------------------------------


def test_conversions_not_attributed():
    arms = {arm: VariantStats(v.n, 0, 0) for arm, v in computation("results").variants.items()}
    r = assert_fail(evaluate(results=dataclasses.replace(computation("results"), variants=arms)), "attribution", "conversions_not_attributed")
    assert "different identifier" in r.detail and "before the first exposure" in r.detail
    assert "cannot tell" in r.detail


def test_counts_mismatch_names_the_arm_and_both_numbers():
    variants = dict(computation("results").variants)
    variants["control"] = VariantStats(203, 40, 40)
    r = assert_fail(evaluate(results=dataclasses.replace(computation("results"), variants=variants)), "attribution", "counts_mismatch")
    assert "conversions differ (control: ledger 41, platform 40)" in r.detail


def test_counts_read_as_floats_are_shown_as_whole_numbers():
    variants = dict(computation("results").variants)
    variants["control"] = VariantStats(203.0, 40.0, 40.0)
    r = assert_fail(evaluate(results=dataclasses.replace(computation("results"), variants=variants)), "attribution", "counts_mismatch")
    assert "conversions differ (control: ledger 41, platform 40)" in r.detail
    assert "identities differ" not in r.detail


def test_counts_mismatch_on_identities():
    variants = dict(computation("results").variants)
    variants["control"] = VariantStats(200, 41, 41)
    r = assert_fail(evaluate(results=dataclasses.replace(computation("results"), variants=variants)), "attribution", "counts_mismatch")
    assert "identities differ (control: ledger 203, platform 200)" in r.detail


def test_an_arm_the_platform_lacks_is_a_mismatch():
    variants = {"control": computation("results").variants["control"]}
    r = assert_fail(evaluate(results=dataclasses.replace(computation("results"), variants=variants)), "attribution", "counts_mismatch")
    assert "treatment: ledger 197, platform 0" in r.detail


def test_identities_excluded():
    exposures = dataclasses.replace(computation("exposures"), excluded_identities=3)
    r = assert_fail(evaluate(exposures=exposures), "attribution", "identities_excluded")
    assert "3" in r.detail


def test_exclusion_explains_the_missing_identities():
    variants = dict(computation("results").variants)
    variants["control"] = VariantStats(200, 41, 41)
    results = evaluate(
        results=dataclasses.replace(computation("results"), variants=variants),
        exposures=dataclasses.replace(computation("exposures"), excluded_identities=3),
    )
    assert_fail(results, "attribution", "identities_excluded")


@pytest.mark.parametrize(
    "ledger, expect",
    [
        (clean_ledger(control=40, treatment=360), "control has 40 identities"),
        (clean_ledger(control_rate=0.01), "control has 203 identities and 2 conversions"),
    ],
)
def test_below_floor_is_skip(ledger, expect):
    r = assert_skip_with_cause(evaluate_hops(ledger, clean_observation(ledger)), "attribution", "below_floor")
    assert expect in r.detail
    assert "50 identities and 5 conversions" in r.detail


def test_nothing_sent_and_nothing_counted_is_below_the_floor_not_a_failure():
    ledger = clean_ledger(control_rate=0.0, treatment_rate=0.0)
    r = assert_skip_with_cause(evaluate_hops(ledger, clean_observation(ledger)), "attribution", "below_floor")
    assert "0 conversions" in r.detail


def test_a_mismatch_below_the_floor_is_still_a_failure():
    ledger = clean_ledger(control=40, treatment=360)
    obs = clean_observation(ledger)
    variants = dict(obs.results.variants)
    variants["control"] = VariantStats(39, 8, 8)
    obs = dataclasses.replace(obs, results=dataclasses.replace(obs.results, variants=variants))
    assert_fail(evaluate_hops(ledger, obs), "attribution", "counts_mismatch")


# ---- hop 9: stats ---------------------------------------------------------------------------

# Worked by hand with math only, never with expcheck.stats, so the tests below have an independent referee.
AA_INFERENCE = Inference(-0.01980933514918902, -0.40514151858286346, 0.3655228482844854, 0.4598709922910141)  # 203/41 vs 197/39
SKEWED_INFERENCE = Inference(0.7666666666666666, 0.1836790348596118, 1.3496542984737214, 0.9950238202751364)  # 250/50 vs 150/53


def with_stats(**changes):
    """The clean results with some of the platform's figures replaced."""
    results = computation("results")
    return dataclasses.replace(results, inference=dataclasses.replace(results.inference, **changes))


def with_srm(p_value):
    return dataclasses.replace(computation("results"), srm_p_value=p_value)


def with_inference(ledger, inference):
    obs = clean_observation(ledger)
    return dataclasses.replace(obs, results=dataclasses.replace(obs.results, inference=inference))


@pytest.mark.parametrize("name", ["lift", "ci_low", "ci_high", "chance_to_win"])
def test_a_figure_the_platform_gets_wrong_is_named(name):
    wrong = getattr(CLEAN_INFERENCE, name) - 0.01
    r = assert_fail(evaluate(results=with_stats(**{name: wrong})), "stats", "stats_mismatch")
    assert r.detail.startswith(f"{name}: platform ") and ";" not in r.detail


def test_the_mismatch_shows_both_values():
    r = assert_fail(evaluate(results=with_stats(lift=0.7241834839668193)), "stats", "stats_mismatch")
    assert r.detail == "lift: platform 0.724183, recomputed 0.734183"


def test_every_wrong_figure_is_named():
    r = assert_fail(evaluate(results=with_stats(ci_low=0.0, ci_high=2.0)), "stats", "stats_mismatch")
    assert r.detail == "ci_low: platform 0, recomputed 0.155114; ci_high: platform 2, recomputed 1.31325"


def test_a_difference_below_the_tolerance_passes():
    assert result(evaluate(results=with_stats(lift=CLEAN_INFERENCE.lift + 1e-9)), "stats").status == "PASS"


def test_no_statistics_over_the_floors_is_a_mismatch():
    r = assert_fail(evaluate(results=dataclasses.replace(computation("results"), inference=None)), "stats", "stats_mismatch")
    assert r.detail == "the platform reported no statistics although both arms are over the floors"


def test_an_interval_that_spans_zero_is_reported_as_such():
    ledger = clean_ledger(control_rate=0.2, treatment_rate=0.2)  # an A/A: the same rate in both arms
    r = result(evaluate_hops(ledger, with_inference(ledger, AA_INFERENCE)), "stats")
    assert (r.status, r.detail) == (
        "PASS",
        "lift -2.0% (-40.5% to +36.6%, spans zero), chance to win 46.0%: matches the recomputation",
    )


def test_an_aa_interval_that_excludes_zero_is_a_mismatch():
    ledger = clean_ledger(control_rate=0.2, treatment_rate=0.2)
    wrong = dataclasses.replace(AA_INFERENCE, ci_high=-0.1)
    assert_fail(evaluate_hops(ledger, with_inference(ledger, wrong)), "stats", "stats_mismatch")


def test_an_srm_the_platform_reports_is_compared():
    r = result(evaluate(results=with_srm(CLEAN_SRM_P)), "stats")
    assert r.status == "PASS" and r.detail.endswith("chance to win 99.4%, SRM p 0.764: matches the recomputation")


def test_an_srm_the_platform_gets_wrong_is_named():
    r = assert_fail(evaluate(results=with_srm(CLEAN_SRM_P + 0.01)), "stats", "stats_mismatch")
    assert r.detail == "srm_p_value: platform 0.774177, recomputed 0.764177"


def test_an_srm_the_platform_does_not_report_is_not_judged():
    ledger = clean_ledger(control=250, treatment=150)  # a split no fair 50/50 draw gives (p below 0.000001)
    r = result(evaluate_hops(ledger, with_inference(ledger, SKEWED_INFERENCE)), "stats")
    assert r.status == "PASS" and "SRM" not in r.detail


def test_an_empty_arm_leaves_the_lift_undefined():
    ledger = clean_ledger(control=400, treatment=0)
    r = assert_skip_with_cause(evaluate_hops(ledger, clean_observation(ledger)), "stats", "stats_undefined")
    assert "control 400/80, treatment 0/0" in r.detail
    assert r.fix == CAUSES["stats_undefined"].fix


def test_stats_wait_for_the_counts_to_be_right():
    variants = dict(computation("results").variants)
    variants["control"] = VariantStats(203, 40, 40)
    results = evaluate(results=dataclasses.replace(computation("results"), variants=variants))
    assert_fail(results, "attribution", "counts_mismatch")
    assert_blocked(results, ("stats",), "attribution")


def test_stats_below_the_floor_are_blocked_by_attribution():
    ledger = clean_ledger(control=40, treatment=360)
    assert_blocked(evaluate_hops(ledger, clean_observation(ledger)), ("stats",), "attribution")


# ---- dependencies and guarantees ------------------------------------------------------------


def test_dependents_are_skipped_never_passed():
    results = evaluate(events=WarehouseEvents(511, ("$flag_exposure",)))
    assert_fail(results, "metric-name", "event_name_absent")
    assert_blocked(results, ("attribution", "stats"), "metric-name")
    assert result(results, "compute").status == "PASS"  # hop 7 does not depend on hop 6


def test_two_blockers_are_both_named():
    results = evaluate(
        events=WarehouseEvents(511, ("$flag_exposure",)),
        results=dataclasses.replace(computation("results"), as_of=None),
    )
    assert_blocked(results, ("attribution", "stats"), "metric-name and compute")


def test_diagnose_never_reads_fault_ids():
    assert list(inspect.signature(evaluate_hops).parameters) == ["ledger", "obs"]


def test_every_cause_is_complete():
    for cause_id in TABLE_CAUSES:
        cause = CAUSES[cause_id]
        assert cause.id == cause_id
        assert cause.fix.strip()
        assert cause.fix.isascii()
        assert 1 <= cause.hop <= 9
        assert set(cause.docs_items) <= set(range(1, 8))


def test_the_table_of_causes_is_exactly_the_documented_one():
    assert set(CAUSES) == set(TABLE_CAUSES) | {"instance_error"}


def test_every_result_text_is_ascii():
    for tweak in ({}, {"connection": None}, {"experiment_status": "created"}, {"instance_status": 500}):
        for r in evaluate(**tweak):
            assert r.detail.isascii() and (r.fix or "").isascii(), r
