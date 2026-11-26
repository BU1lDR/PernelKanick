"""The scenario driver on fakes: one shared call trace, an injected clock, no network."""

from __future__ import annotations

import re
import time

import pytest
import requests

from expcheck.api import AdapterMismatch, Organisation
from expcheck.ledger import CANARY_EVENTS
from expcheck.safety import SafetyError
from expcheck.scenario import (
    EVENT,
    POLL_INTERVAL_S,
    CanaryResult,
    EvalResult,
    Observation,
    ScenarioConfig,
    default_sdk_factory,
    expected_events,
    new_run_id,
    run_scenario,
    send_canary,
)
from tests.unit.fake_session import ENV_KEY, FakeSession, VERSION
from tests.unit.fakes import (
    FakeApi,
    FakeClock,
    FakeExperimentMeta,
    FakeFlag,
    FakeSdk,
    done_exposures,
    done_results,
    http_error,
    pending_exposures,
    pending_results,
    split_at,
)

SERVER = "http://localhost:8000"
EVENTS = "http://localhost:8000/api/"
TOKEN = "tok-secret-123"
GOOD_CANARY = CanaryResult(202, 1, (), None)


class Rig:
    """One scenario run on fakes that all write to the same trace."""

    def __init__(self, **cfg) -> None:
        self.trace: list[str] = []
        self.clock = FakeClock(self.trace)
        self.api = FakeApi(self.trace)
        self.sdk = FakeSdk(self.trace)  # identities 0..202 land in control, 203..399 in treatment
        self.canary_calls: list[tuple[str, str, str]] = []
        self.canary_result = GOOD_CANARY
        self.factory_calls: list[tuple[str, str, str]] = []
        settings = {"server": SERVER, "events_url": EVENTS, "token": TOKEN, **cfg}
        self.cfg = ScenarioConfig(**settings)

    def _factory(self, env_key, api_url, events_url):
        self.factory_calls.append((env_key, api_url, events_url))
        return self.sdk

    def _canary(self, events_url, env_key, run_id):
        self.trace.append("canary")
        self.canary_calls.append((events_url, env_key, run_id))
        return self.canary_result

    def run(self):
        return run_scenario(self.api, self.cfg, self._factory, sleep=self.clock.sleep, clock=self.clock, canary=self._canary)

    def api_calls(self, name: str) -> list[tuple[tuple, dict]]:
        return self.api.args_of(name)


def test_observation_defaults_are_empty():
    obs = Observation()
    assert obs.evaluations == {} and obs.options == () and obs.rest_calls == 0
    assert obs.connection is None and obs.results is None and obs.fatal_error is None and obs.cleaned_up is False
    assert obs.adapter_mismatch is None


def test_config_hides_the_token_in_repr():
    cfg = ScenarioConfig(server=SERVER, events_url=EVENTS, token=TOKEN)
    assert TOKEN not in repr(cfg)
    assert (cfg.n, cfg.control_rate, cfg.treatment_rate, cfg.keep, cfg.compute_timeout_s) == (400, 0.20, 0.35, False, 90.0)


def test_two_passes_in_order():
    rig = Rig()
    ledger, _ = rig.run()
    first_track = rig.trace.index("sdk.track_event")
    assert rig.trace[:first_track].count("sdk.get_experiment_flag") == 400
    assert rig.trace.count("sdk.get_experiment_flag") == 400
    tracked = [identifier for _, identifier in rig.sdk.tracked]
    assert {event for event, _ in rig.sdk.tracked} == {EVENT}
    assert sorted(tracked) == ledger.identifiers_to_convert()
    for arm, converters in (("control", 41), ("treatment", 69)):
        ids = {r.identifier for r in ledger.records if r.arm == arm and r.converted}
        assert len(ids) == converters and ids <= set(tracked)


def test_default_scenario_numbers():
    rig = Rig()
    ledger, obs = rig.run()
    assert (obs.exposures_sent, obs.conversions_sent) == (400, 110)
    assert ledger.expected_event_total() + CANARY_EVENTS == 511
    assert obs.events.total == 511 and obs.events_retry is None
    assert obs.fatal_error is None and obs.cleaned_up is True
    assert obs.rest_calls == rig.api.calls and obs.elapsed_s == 0.0


def test_setup_order_and_arguments():
    rig = Rig()
    _, obs = rig.run()
    name = obs.project_name
    setup = [
        "probe", "create_organisation", "create_project", "create_environment", "create_warehouse_connection", "create_feature",
        "add_option", "create_metric", "create_experiment", "start_experiment", "get_feature", "list_metrics", "get_experiment",
    ]  # fmt: skip
    assert [t[4:] for t in rig.trace if t.startswith("api.")][: len(setup)] == setup
    assert rig.api_calls("create_organisation") == [((name,), {})]
    assert rig.api_calls("create_project") == [((1, name), {})]
    assert rig.api_calls("create_environment") == [((2, name), {})]
    assert rig.api_calls("create_warehouse_connection") == [((ENV_KEY,), {})]
    assert rig.api_calls("create_feature") == [((2, f"{name}_flag"), {})]
    assert rig.api_calls("add_option") == [((2, 5, "treatment", "treatment"), {})]
    assert rig.api_calls("create_metric") == [((ENV_KEY, f"{name}_metric", "calc_done"), {})]
    assert rig.api_calls("create_experiment") == [((ENV_KEY, f"{name}_exp", 5, 7, {6: 50}), {})]
    assert rig.api_calls("start_experiment") == [((ENV_KEY, 8), {})]


def test_setup_readback_is_recorded():
    _, obs = Rig().run()
    assert (obs.instance_status, obs.instance_error, obs.server_version) == (200, None, VERSION)
    assert obs.connection.status == "connected" and obs.experiment_status == "running"
    assert [(o.key, o.value) for o in obs.options] == [("treatment", "treatment")]
    assert (obs.metric.name, obs.metric.event) == (f"{obs.project_name}_metric", "calc_done")


def test_connected_warehouse_is_not_tested_again_but_a_pending_one_is():
    rig = Rig()
    rig.run()
    assert rig.api_calls("test_warehouse_connection") == []
    rig = Rig()
    rig.api.connection_status = "pending_connection"
    _, obs = rig.run()
    assert rig.api_calls("test_warehouse_connection") == [((ENV_KEY, 4), {})]
    assert obs.connection.status == "pending_connection"


def test_sdk_factory_receives_environment_key_and_urls():
    rig = Rig(server="http://localhost:8000/")
    rig.run()
    assert rig.factory_calls == [(ENV_KEY, "http://localhost:8000/api/v1/", EVENTS)]


def test_canary_goes_out_after_the_conversions_and_before_the_flush():
    rig = Rig()
    _, obs = rig.run()
    last_track = len(rig.trace) - 1 - rig.trace[::-1].index("sdk.track_event")
    assert last_track < rig.trace.index("canary") < rig.trace.index("sdk.flush_events") < rig.trace.index("sdk.close")
    assert rig.canary_calls == [(EVENTS, ENV_KEY, obs.project_name.removeprefix("expcheck_"))]
    assert obs.canary == GOOD_CANARY


def test_stats_read_after_flush_only():
    rig = Rig()
    rig.run()
    flush, close = rig.trace.index("sdk.flush_events"), rig.trace.index("sdk.close")
    assert flush < close < rig.trace.index("api.get_warehouse_events")
    assert rig.trace.count("api.get_warehouse_events") == 1


def test_mismatch_waits_65s_and_rereads_once():
    rig = Rig()
    rig.api.totals = [300, 511]
    _, obs = rig.run()
    assert rig.clock.sleeps.count(65) == 1
    assert (obs.events.total, obs.events_retry.total) == (300, 511)
    assert obs.events_retry.names == ()
    assert rig.api_calls("get_warehouse_events") == [((ENV_KEY,), {}), ((ENV_KEY,), {"include_names": False})]
    last_read = len(rig.trace) - 1 - rig.trace[::-1].index("api.get_warehouse_events")
    assert rig.trace.index("api.get_warehouse_events") < rig.trace.index("sleep(65)") < last_read
    assert obs.elapsed_s == 65


def test_a_second_mismatch_is_reported_not_retried_again():
    rig = Rig()
    rig.api.totals = [300, 300]
    _, obs = rig.run()
    assert rig.clock.sleeps.count(65) == 1 and len(rig.api_calls("get_warehouse_events")) == 2
    assert obs.events_retry.total == 300


def test_expected_total_follows_the_canary():
    rig = Rig()
    rig.canary_result = CanaryResult(400, 0, ("timestamp too old",), None)
    rig.api.totals = [510]
    ledger, obs = rig.run()
    assert 65 not in rig.clock.sleeps and obs.events_retry is None
    assert expected_events(ledger, GOOD_CANARY) == 511
    assert expected_events(ledger, obs.canary) == 510
    assert expected_events(ledger, None) == 510
    assert expected_events(ledger, CanaryResult(None, None, (), "ConnectionError")) == 510


def test_compute_poll_until_as_of_advances():
    rig = Rig()
    rig.api.results = [pending_results(), pending_results(), done_results()]
    rig.api.exposures = [done_exposures()]
    _, obs = rig.run()
    assert len(rig.api_calls("get_results")) == 3
    assert len(rig.api_calls("get_exposures")) == 1  # a settled computation is not polled again
    assert obs.compute_seconds == 2 * POLL_INTERVAL_S
    assert obs.results.as_of is not None and obs.exposures.as_of is not None


def test_both_computations_refreshed_and_polled():
    rig = Rig()
    rig.api.results = [pending_results(), done_results()]
    rig.api.exposures = [pending_exposures(), pending_exposures(), done_exposures()]
    _, obs = rig.run()
    assert len(rig.api_calls("refresh_results")) == 1 and len(rig.api_calls("refresh_exposures")) == 1
    first_poll = min(rig.trace.index("api.get_results"), rig.trace.index("api.get_exposures"))
    assert rig.trace.index("api.refresh_results") < first_poll and rig.trace.index("api.refresh_exposures") < first_poll
    assert len(rig.api_calls("get_results")) == 2 and len(rig.api_calls("get_exposures")) == 3
    assert obs.compute_seconds == 2 * POLL_INTERVAL_S


def test_compute_timeout_leaves_as_of_none():
    rig = Rig(compute_timeout_s=10.0)
    rig.api.results = [pending_results()]
    rig.api.exposures = [pending_exposures()]
    _, obs = rig.run()
    assert obs.results.as_of is None and obs.exposures.as_of is None and obs.compute_seconds is None
    assert 10 <= sum(rig.clock.sleeps) <= 10 + POLL_INTERVAL_S
    rig = Rig(compute_timeout_s=10.0)
    rig.api.exposures = [pending_exposures()]
    _, obs = rig.run()
    assert obs.results.as_of is not None and obs.exposures.as_of is None and obs.compute_seconds is None


def test_a_compute_error_ends_the_poll_early():
    rig = Rig()
    failed = pending_results()
    rig.api.results = [type(failed)(None, failed.refresh_requested_at, failed.refresh_requested_at, False, {}, None, None)]
    _, obs = rig.run()
    assert len(rig.api_calls("get_results")) == 1 and obs.results.last_error_at is not None
    assert obs.compute_seconds is None


def test_a_missing_payload_counts_as_not_advanced():
    rig = Rig(compute_timeout_s=3.0)
    rig.api.results = [None]
    _, obs = rig.run()
    assert obs.results is None and obs.compute_seconds is None
    assert len(rig.api_calls("get_results")) >= 3


def test_refresh_429_waits_then_retries_once():
    rig = Rig()
    rig.api.results_refresh = [429, 202]
    _, obs = rig.run()
    assert rig.clock.sleeps.count(330) == 1
    assert len(rig.api_calls("refresh_results")) == 2 and len(rig.api_calls("refresh_exposures")) == 1
    assert (obs.results_refresh_status, obs.exposures_refresh_status) == (202, 202)
    rig = Rig()
    rig.api.results_refresh = [429]
    _, obs = rig.run()
    assert len(rig.api_calls("refresh_results")) == 2 and rig.clock.sleeps.count(330) == 1
    assert obs.results_refresh_status == 429 and obs.exposures_refresh_status == 202
    assert rig.api_calls("get_results") == [] and obs.results is None  # a throttled refresh is not awaited
    assert obs.exposures.as_of is not None


def test_both_429_wait_once_and_retry_both():
    rig = Rig()
    rig.api.results_refresh = [429, 202]
    rig.api.exposures_refresh = [429, 202]
    rig.run()
    assert rig.clock.sleeps.count(330) == 1
    assert len(rig.api_calls("refresh_results")) == 2 and len(rig.api_calls("refresh_exposures")) == 2


def test_other_refresh_statuses_are_recorded_and_not_awaited():
    rig = Rig()
    rig.api.exposures_refresh = [400]
    _, obs = rig.run()
    assert obs.exposures_refresh_status == 400 and 330 not in rig.clock.sleeps
    assert len(rig.api_calls("refresh_exposures")) == 1 and rig.api_calls("get_exposures") == [] and obs.exposures is None


STEPS = [
    "create_project", "create_environment", "create_warehouse_connection", "create_feature", "add_option",
    "create_metric", "create_experiment", "start_experiment", "get_feature", "list_metrics", "get_experiment",
]  # fmt: skip


@pytest.mark.parametrize("step", STEPS)
def test_cleanup_runs_once_after_exception(step):
    rig = Rig()
    rig.api.raises[step] = RuntimeError("boom")
    ledger, obs = rig.run()
    assert ledger is None and "RuntimeError" in obs.fatal_error and "boom" in obs.fatal_error
    assert rig.api_calls("delete_organisation") == [((Organisation(1, obs.project_name),), {})]
    assert obs.cleaned_up is True and "sdk.get_experiment_flag" not in rig.trace


def test_nothing_to_clean_when_the_organisation_was_never_created():
    rig = Rig()
    rig.api.raises["create_organisation"] = RuntimeError("boom")
    _, obs = rig.run()
    assert obs.fatal_error and rig.api_calls("delete_organisation") == [] and obs.cleaned_up is False
    assert obs.project_name is None


def test_an_adapter_mismatch_is_kept_as_such_for_the_report():
    rig = Rig()
    mismatch = AdapterMismatch("/api/v1/projects/", 404, "gone")
    rig.api.raises["create_project"] = mismatch
    _, obs = rig.run()
    assert obs.adapter_mismatch is mismatch
    assert obs.fatal_error.startswith("AdapterMismatch") and obs.cleaned_up is True


def test_other_errors_are_not_adapter_mismatches():
    rig = Rig()
    rig.api.raises["create_project"] = RuntimeError("boom")
    _, obs = rig.run()
    assert obs.adapter_mismatch is None and obs.fatal_error.startswith("RuntimeError")


def test_cleanup_runs_once_on_keyboard_interrupt():
    rig = Rig()
    rig.sdk.fail = lambda index: KeyboardInterrupt() if index == 3 else None
    with pytest.raises(KeyboardInterrupt):
        rig.run()
    assert len(rig.api_calls("delete_organisation")) == 1
    assert rig.trace.index("sdk.close") < rig.trace.index("api.delete_organisation")


def test_the_organisation_is_deleted_last_and_nothing_is_completed_first():
    rig = Rig()
    rig.run()
    assert rig.trace[-1] == "api.delete_organisation"
    assert not any("complete" in t for t in rig.trace)


def test_keep_skips_cleanup():
    rig = Rig(keep=True)
    _, obs = rig.run()
    assert rig.api_calls("delete_organisation") == []
    assert obs.project_name.startswith("expcheck_") and obs.cleaned_up is False and obs.cleanup_error is None


def test_cleanup_failure_is_reported_not_raised():
    rig = Rig()
    rig.api.raises["delete_organisation"] = AdapterMismatch("/api/v1/organisations/<id>/", 500, "boom")
    ledger, obs = rig.run()
    assert ledger is not None and obs.cleaned_up is False
    assert "500" in obs.cleanup_error and obs.fatal_error is None


@pytest.mark.parametrize("server, allow", [("https://flags.example.com", ()), ("https://api.flagsmith.com", ("api.flagsmith.com",))])
def test_remote_target_refused_before_any_call(server, allow):
    rig = Rig(server=server, allow_remote=allow)
    with pytest.raises(SafetyError):
        rig.run()
    assert rig.api.log == [] and rig.factory_calls == []


def test_the_events_url_is_guarded_too():
    rig = Rig(events_url="https://events.api.flagsmith.com/")
    with pytest.raises(SafetyError):
        rig.run()
    assert rig.api.log == [] and rig.factory_calls == []


def test_run_id_unique_and_names_prefixed():
    first, second = new_run_id(), new_run_id()
    assert first != second and re.fullmatch(r"[0-9a-f]{8}", first)
    rig = Rig()
    _, obs = rig.run()
    run_id = obs.project_name.removeprefix("expcheck_")
    assert re.fullmatch(r"[0-9a-f]{8}", run_id)
    created = [
        rig.api_calls("create_organisation")[0][0][0], rig.api_calls("create_project")[0][0][1],
        rig.api_calls("create_environment")[0][0][1], rig.api_calls("create_feature")[0][0][1],
        rig.api_calls("create_metric")[0][0][1], rig.api_calls("create_experiment")[0][0][1],
    ]  # fmt: skip
    assert all(name.startswith(f"expcheck_{run_id}") for name in created)
    assert all(i.startswith(f"expcheck_{run_id}_") for i in obs.evaluations) and len(obs.evaluations) == 400
    assert sorted(obs.evaluations)[0].endswith("_0000") and sorted(obs.evaluations)[-1].endswith("_0399")


def test_evaluation_error_recorded_with_http_status():
    rig = Rig()
    rig.sdk.fail = lambda index: http_error(403)
    ledger, obs = rig.run()
    assert ledger is None and obs.fatal_error is None and obs.cleaned_up is True
    assert len(obs.evaluations) == 400
    assert all(e.http_status == 403 and e.arm is None and e.error.startswith("FlagsmithAPIError") for e in obs.evaluations.values())
    for later in ("sdk.track_event", "canary", "api.get_warehouse_events", "api.refresh_results"):
        assert later not in rig.trace  # nothing was exposed, so nothing is sent
    assert "sdk.close" in rig.trace


def test_evaluation_errors_without_a_status_and_partial_failure():
    rig = Rig()
    rig.sdk.fail = lambda index: RuntimeError(f"bad {ENV_KEY} {TOKEN}") if index < 10 else None
    ledger, obs = rig.run()
    errors = [e for e in obs.evaluations.values() if e.error]
    assert len(errors) == 10 and all(e.http_status is None for e in errors)
    assert all(ENV_KEY not in e.error and TOKEN not in e.error and "***" in e.error for e in errors)
    assert obs.exposures_sent == 390 and len(ledger.records) == 390  # the rest of the run goes on


def test_not_enrolled_identities_get_no_arm_and_send_nothing():
    rig = Rig()
    rig.sdk.arm_of = lambda index: None if index < 10 else ("control" if index < 203 else "treatment")
    rig.sdk.override = {
        10: FakeFlag(None, experiment=FakeExperimentMeta(in_experiment=True)),  # unkeyed option: in the experiment, no variant
        11: FakeFlag("control", enabled=False),  # flag off: the SDK records no exposure
    }
    ledger, obs = rig.run()
    ids = sorted(obs.evaluations)
    assert obs.evaluations[ids[0]] == EvalResult(None, False, None, None)
    assert obs.evaluations[ids[10]] == EvalResult(None, True, None, None)
    assert obs.evaluations[ids[11]].arm is None
    assert obs.evaluations[ids[12]] == EvalResult("control", True, None, None)
    assert obs.exposures_sent == 388 and {r.identifier for r in ledger.records}.isdisjoint(ids[:12])


def test_no_enrolled_identity_blocks_the_sends():
    rig = Rig()
    rig.sdk.arm_of = lambda index: None
    ledger, obs = rig.run()
    assert ledger is None and obs.exposures_sent == 0 and obs.cleaned_up is True
    for later in ("sdk.track_event", "canary", "api.get_warehouse_events"):
        assert later not in rig.trace


def test_unknown_arm_is_a_fatal_error_not_a_crash():
    rig = Rig()
    rig.sdk.arm_of = lambda index: "weird"
    ledger, obs = rig.run()
    assert ledger is None and "weird" in obs.fatal_error and obs.cleaned_up is True


@pytest.mark.parametrize("probe", [(None, "ConnectionError", None), (401, None, VERSION), (404, None, VERSION)])
def test_blocked_when_the_instance_does_not_answer_properly(probe):
    rig = Rig()
    rig.api.probe_result = probe
    ledger, obs = rig.run()
    assert ledger is None and obs.fatal_error is None
    assert (obs.instance_status, obs.instance_error, obs.server_version) == probe
    assert rig.api_calls("create_organisation") == [] and rig.factory_calls == [] and obs.cleaned_up is False


def test_blocked_when_the_experiment_is_not_running():
    rig = Rig()
    rig.api.experiment_status = "created"
    ledger, obs = rig.run()
    assert ledger is None and obs.experiment_status == "created" and obs.cleaned_up is True
    assert rig.factory_calls == [] and "api.get_warehouse_events" not in rig.trace


def test_blocked_when_the_warehouse_is_not_connected():
    rig = Rig()
    rig.api.connection_status = "pending_connection"
    ledger, obs = rig.run()
    assert ledger is None and obs.connection.status == "pending_connection" and obs.cleaned_up is True
    assert rig.factory_calls == [] and obs.experiment_status == "running"  # setup still finished, so hop 3 has facts


def test_config_flows_into_the_ledger():
    rig = Rig(n=100, control_rate=0.1, treatment_rate=0.5)
    rig.sdk.arm_of = split_at(50)
    ledger, obs = rig.run()
    assert (obs.exposures_sent, obs.conversions_sent) == (100, 30)
    assert {arm: v.n for arm, v in ledger.per_arm().items()} == {"control": 50, "treatment": 50}
    assert rig.api.args_of("get_warehouse_events")  # and the run read the totals


def test_secrets_never_reach_the_observation():
    rig = Rig()
    rig.api.raises["create_metric"] = RuntimeError(f"boom {TOKEN} {ENV_KEY}")
    _, obs = rig.run()
    assert TOKEN not in obs.fatal_error and ENV_KEY not in obs.fatal_error and "***" in obs.fatal_error


def test_default_sdk_factory_wires_urls(monkeypatch):
    seen = {}

    class Spy:
        def __init__(self, **kwargs):
            seen.update(kwargs)

    monkeypatch.setattr("flagsmith.Flagsmith", Spy)
    sdk = default_sdk_factory(ENV_KEY, "http://localhost:8000/api/v1/", EVENTS)
    assert isinstance(sdk, Spy)
    assert seen["environment_key"] == ENV_KEY and seen["api_url"] == "http://localhost:8000/api/v1/"
    assert seen["enable_events"] is True and seen["event_processor_config"].events_api_url == EVENTS
    assert not seen.get("enable_local_evaluation")


# -- the canary -------------------------------------------------------------------------------


def canary_session(status, body=None, text=None):
    fake = FakeSession()
    fake.respond("POST", "/api/v1/events", status, body, text)
    return fake


def test_canary_posts_one_valid_event_in_the_sdk_shape():
    fake = canary_session(202, {"accepted": 1, "rejected": []})
    before = int(time.time() * 1000)
    result = send_canary(EVENTS, ENV_KEY, "abc12345", session=fake)
    assert result == CanaryResult(202, 1, (), None)
    (call,) = fake.calls
    assert (call.method, call.url) == ("POST", "http://localhost:8000/api/v1/events")
    assert call.headers["X-Environment-Key"] == ENV_KEY
    assert call.headers["Content-Type"] == "application/json; charset=utf-8"
    assert re.fullmatch(r"flagsmith-python-sdk/\S+", call.headers["Flagsmith-SDK-User-Agent"])
    (event,) = call.json["events"]
    assert (event["event"], event["identifier"]) == ("expcheck_canary", "expcheck_abc12345_canary")
    assert set(event) == {"event", "feature_name", "identifier", "value", "traits", "metadata", "timestamp"}
    assert before <= event["timestamp"] <= int(time.time() * 1000) + 1


def test_canary_url_works_with_or_without_the_trailing_slash():
    for url in ("http://localhost:8000/api", "http://localhost:8000/api/"):
        fake = canary_session(202, {"accepted": 1, "rejected": []})
        send_canary(url, ENV_KEY, "abc12345", session=fake)
        assert fake.calls[0].url == "http://localhost:8000/api/v1/events"


def test_canary_rejection_texts_come_from_the_server():
    body = {"accepted": 0, "rejected": [{"index": 0, "error": "timestamp: Timestamp is older than 10 days."}]}
    result = send_canary(EVENTS, ENV_KEY, "abc12345", session=canary_session(400, body))
    assert result == CanaryResult(400, 0, ("timestamp: Timestamp is older than 10 days.",), None)


@pytest.mark.parametrize(
    "status, body, text",
    [
        (403, {"detail": "Invalid or missing Environment Key"}, None),
        (404, {"detail": "This environment does not store events in Flagsmith."}, None),
        (400, None, "events must be non-empty"),
    ],
)
def test_canary_4xx_without_a_list_keeps_the_detail_text(status, body, text):
    result = send_canary(EVENTS, ENV_KEY, "abc12345", session=canary_session(status, body, text))
    assert result.status == status and result.accepted is None and result.error is None
    assert result.rejected == ((body or {}).get("detail", text),)


def test_canary_redacts_the_environment_key_from_server_text():
    result = send_canary(EVENTS, ENV_KEY, "abc12345", session=canary_session(403, {"detail": f"bad key {ENV_KEY}"}))
    assert result.rejected == ("bad key ***",)


def test_canary_transport_error_keeps_the_class_name_only():
    fake = FakeSession()
    fake.fail_with(requests.ConnectionError(f"HTTPSConnectionPool(host='x'): url /api/v1/events key {ENV_KEY}"))
    assert send_canary(EVENTS, ENV_KEY, "abc12345", session=fake) == CanaryResult(None, None, (), "ConnectionError")


def test_canary_with_an_unreadable_success_body():
    result = send_canary(EVENTS, ENV_KEY, "abc12345", session=canary_session(202, None, "ok"))
    assert result == CanaryResult(202, None, (), None)
