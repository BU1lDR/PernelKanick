"""Fault injection: the table, how each fault is planted, the compose control and the self-test.

The scenario tests run on the same fakes as test_scenario.py. The self-test tests script the runner
and the diagnosis, so they say nothing about the diagnosis itself (test_diagnose.py does that).
"""

from __future__ import annotations

import dataclasses
import inspect
import json
import re
import subprocess
import time
from types import SimpleNamespace

import pytest

from expcheck.diagnose import CAUSES, HOPS, HopResult, evaluate_hops
from expcheck.faults import (
    FAULTS,
    ComposeControl,
    ControlError,
    FaultOutcome,
    NotRunning,
    SelfTest,
    caught,
    parse_inject,
    run_selftest,
)
from expcheck.report import render_selftest, render_selftest_json, selftest_exit_code
from expcheck.scenario import TASK_PROCESSOR, CanaryResult, Observation, ScenarioConfig, post_events, refused, run_scenario, send_canary
from tests.unit.fake_session import ENV_KEY
from tests.unit.fakes import FakeCompose, FakeSdk, http_error, pending_exposures, pending_results
from tests.unit.test_scenario import EVENTS, SERVER, TOKEN, Rig, canary_session

INVALID_KEY = "expcheck_invalid_key"


# ---- the table ---------------------------------------------------------------------------------


def test_fault_table_complete():
    assert list(FAULTS) == [f"F{i}" for i in range(1, 11)]
    assert all(f.cause in CAUSES for f in FAULTS.values())
    assert all(CAUSES[f.cause].hop == f.hop for f in FAULTS.values())
    assert [f.id for f in FAULTS.values() if f.needs_compose] == ["F8"]
    assert all(f.title and f.title == f.title.strip() for f in FAULTS.values())


@pytest.mark.parametrize(
    "fid, hop, cause",
    [
        ("F1", 6, "event_name_case"),
        ("F2", 5, "events_url_unreachable"),
        ("F3", 4, "key_rejected"),
        ("F4", 3, "experiment_not_running"),
        ("F5", 8, "conversions_not_attributed"),
        ("F6", 8, "conversions_not_attributed"),
        ("F7", 3, "option_without_key"),
        ("F8", 7, "task_processor_stalled"),
        ("F9", 2, "no_warehouse_connection"),
        ("F10", 5, "events_rejected"),
    ],
)
def test_expected_hops_and_causes(fid, hop, cause):
    assert (FAULTS[fid].hop, FAULTS[fid].cause) == (hop, cause)


def test_parse_inject():
    assert parse_inject("all") == tuple(f"F{i}" for i in range(1, 11))
    assert parse_inject("ALL") == parse_inject("all")
    assert parse_inject("F1,F8") == ("F1", "F8")
    assert parse_inject(" f3 , F1 ") == ("F3", "F1")
    assert parse_inject("F2,F2") == ("F2",)
    for bad in ("F99", "F1,F99", "", " ", "F1,,F2", "all,F1", "F0", "1"):
        with pytest.raises(ValueError) as err:
            parse_inject(bad)
        assert all(f"F{i}" in str(err.value) for i in (1, 10))  # the message lists the valid ids


def hop(n: int, status: str, cause: str | None = None) -> HopResult:
    c = CAUSES[cause] if cause else None
    return HopResult(n, HOPS[n - 1], status, "detail", cause, c.fix if c else None, c.docs_items if c else ())


def passing() -> list[HopResult]:
    return [hop(n, "PASS") for n in range(1, 9)]


def failing(n: int, cause: str) -> list[HopResult]:
    results = passing()
    results[n - 1] = hop(n, "FAIL", cause)
    return results


def test_caught_requires_fail_at_expected_hop():
    f1 = FAULTS["F1"]
    assert caught(f1, failing(6, "event_name_case"))
    assert not caught(f1, failing(6, "event_name_near_miss"))  # right hop, wrong cause
    assert not caught(f1, failing(5, "events_missing"))  # wrong hop
    assert not caught(f1, failing(5, "event_name_case"))  # the right cause at the wrong hop
    assert not caught(f1, passing())
    skipped = passing()
    skipped[5] = hop(6, "SKIP")
    assert not caught(f1, skipped)
    for status in ("PASS", "SKIP"):
        wrong_status = passing()
        wrong_status[5] = hop(6, status, "event_name_case")  # the right hop and cause, but the hop did not fail
        assert not caught(f1, wrong_status)
    assert not caught(f1, [])


# ---- planting the faults in the scenario -------------------------------------------------------


class FaultRig(Rig):
    """The scenario rig plus a fake compose control and a fake raw ingest; the canary accepts extras."""

    def __init__(self, *inject: str, **cfg) -> None:
        super().__init__(inject=tuple(inject), **cfg)
        self.compose = FakeCompose(self.trace)
        self.canary_extra: list[dict] = []
        self.ingest_calls: list[tuple[str, str, list[dict]]] = []

    def _canary(self, events_url, env_key, run_id, **extra):
        self.canary_extra.append(extra)
        return super()._canary(events_url, env_key, run_id)

    def _ingest(self, events_url, env_key, events):
        self.trace.append("ingest")
        self.ingest_calls.append((events_url, env_key, list(events)))
        return CanaryResult(202, len(events), (), None)

    def run(self):
        return run_scenario(
            self.api, self.cfg, self._factory, sleep=self.clock.sleep, clock=self.clock, canary=self._canary, compose=self.compose, ingest=self._ingest
        )


def test_a_clean_run_plants_nothing():
    rig = FaultRig()
    _, obs = rig.run()
    assert rig.canary_extra == [{}] and rig.ingest_calls == [] and rig.compose.calls == []
    assert rig.api_calls("list_warehouse_connections") == [] and obs.restore_error is None
    assert rig.factory_calls == [(ENV_KEY, f"{SERVER}/api/v1/", EVENTS)]
    assert rig.canary_calls == [(EVENTS, ENV_KEY, obs.project_name.removeprefix("expcheck_"))]


def test_f1_metric_listens_for_another_case():
    rig = FaultRig("F1")
    rig.run()
    assert rig.api_calls("create_metric")[0][0][2] == "Calc_Done"
    assert {event for event, _ in rig.sdk.tracked} == {"calc_done"}  # the app still sends the right name


def test_f2_sdk_and_canary_use_an_events_url_that_goes_nowhere():
    rig = FaultRig("F2")
    rig.run()
    nowhere = f"{SERVER}/nope/"
    assert [c[2] for c in rig.factory_calls] == [nowhere]
    assert [c[0] for c in rig.canary_calls] == [nowhere]


def test_f2_does_not_wait_for_a_cache_that_cannot_explain_the_gap():
    rig = FaultRig("F2")
    rig.canary_result = CanaryResult(404, None, ("Not Found",), None)
    rig.api.totals = [0]
    _, obs = rig.run()
    assert rig.clock.sleeps == [] and obs.events_retry is None  # the canary already says the URL is wrong


def test_a_gap_with_a_healthy_canary_still_waits():
    rig = FaultRig()
    rig.api.totals = [400, 511]
    _, obs = rig.run()
    assert rig.clock.sleeps == [65] and obs.events_retry is not None


def test_f3_the_sdk_and_the_canary_get_a_key_that_belongs_to_no_environment():
    rig = FaultRig("F3")
    rig.run()
    assert [c[0] for c in rig.factory_calls] == [INVALID_KEY]
    assert [c[1] for c in rig.canary_calls] == [INVALID_KEY]
    assert rig.api_calls("create_metric")[0][0][0] == ENV_KEY  # the REST client keeps the real key: only the app is wrong


def test_f3_a_refused_key_leaves_no_traffic_and_records_the_status():
    rig = FaultRig("F3")
    rig.sdk = FakeSdk(rig.trace, fail=lambda i: http_error(403))
    ledger, obs = rig.run()
    assert ledger is None and rig.canary_calls == [] and rig.sdk.tracked == []
    assert {e.http_status for e in obs.evaluations.values()} == {403}


def test_f4_the_experiment_is_never_started():
    rig = FaultRig("F4")
    rig.api.experiment_status = "draft"
    ledger, obs = rig.run()
    assert rig.api_calls("start_experiment") == []
    assert obs.experiment_status == "draft" and ledger is None and rig.sdk.tracked == []  # nothing is sent to a stopped experiment


def test_f5_conversions_use_another_identifier():
    rig = FaultRig("F5")
    ledger, obs = rig.run()
    wanted = ledger.identifiers_to_convert()
    assert sorted(i for _, i in rig.sdk.tracked) == sorted(f"{i}_alt" for i in wanted)
    assert obs.conversions_sent == len(wanted) == 110
    assert rig.trace.count("sdk.get_experiment_flag") == 400 and obs.exposures_sent == 400  # exposures are untouched


def test_f6_conversions_are_posted_raw_and_dated_before_the_first_exposure():
    rig = FaultRig("F6")
    before = int(time.time() * 1000)
    ledger, obs = rig.run()
    after = int(time.time() * 1000)
    assert rig.sdk.tracked == []  # the SDK has no timestamp parameter, so the conversions bypass it
    events = [e for _, _, batch in rig.ingest_calls for e in batch]
    assert sorted(e["identifier"] for e in events) == ledger.identifiers_to_convert()
    assert {e["event"] for e in events} == {"calc_done"} and obs.conversions_sent == len(events) == 110
    assert all(before - 300_000 - 60_000 <= e["timestamp"] <= after - 300_000 + 60_000 for e in events)
    assert all(len(batch) <= 100 for _, _, batch in rig.ingest_calls) and len(rig.ingest_calls) == 2
    assert {(url, key) for url, key, _ in rig.ingest_calls} == {(EVENTS, ENV_KEY)}
    assert rig.trace.index("ingest") < rig.trace.index("canary") < rig.trace.index("sdk.flush_events")


def test_f6_an_ingest_that_fails_is_not_hidden():
    rig = FaultRig("F6")
    rig._ingest = lambda events_url, env_key, events: CanaryResult(400, None, ("bad",), None)
    ledger, obs = rig.run()
    assert ledger is not None and obs.fatal_error is None  # never raised
    assert obs.conversions_sent == 110  # what the app sent; hop 5 compares it with what the warehouse holds


def test_f7_an_option_without_a_key():
    rig = FaultRig("F7")
    _, obs = rig.run()
    assert rig.api_calls("add_option") == [((2, 5, None, "treatment"), {})]
    assert [o.key for o in obs.options] == [None]


def test_f8_stops_the_task_processor_right_before_the_refreshes_and_restarts_it_before_cleanup():
    rig = FaultRig("F8", compute_timeout_s=5.0)
    rig.api.results = [pending_results()]
    rig.api.exposures = [pending_exposures()]
    _, obs = rig.run()
    assert rig.compose.calls == [("stop", TASK_PROCESSOR), ("start", TASK_PROCESSOR)]
    t = rig.trace
    assert t.index("api.get_warehouse_events") < t.index(f"compose.stop({TASK_PROCESSOR})") < t.index("api.refresh_results")
    assert t.index("api.refresh_exposures") < t.index("api.get_results")
    assert t.index("api.get_exposures") < t.index(f"compose.start({TASK_PROCESSOR})") < t.index("api.delete_organisation")
    assert obs.restore_error is None and obs.cleaned_up


def test_f8_without_a_compose_control_is_refused_before_any_call():
    rig = FaultRig("F8")
    with pytest.raises(ValueError, match="compose"):
        run_scenario(rig.api, rig.cfg, rig._factory, sleep=rig.clock.sleep, clock=rig.clock, canary=rig._canary)
    assert rig.api.calls == 0


@pytest.mark.parametrize("boom", [RuntimeError("boom"), KeyboardInterrupt()])
def test_f8_restarts_task_processor_even_when_run_raises(boom):
    rig = FaultRig("F8")
    rig.api.raises["refresh_results"] = boom
    if isinstance(boom, KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            rig.run()
    else:
        _, obs = rig.run()
        assert "boom" in obs.fatal_error
    assert rig.compose.calls == [("stop", TASK_PROCESSOR), ("start", TASK_PROCESSOR)]
    assert rig.trace[-1] == "api.delete_organisation"  # cleanup still ran, after the restart
    assert rig.trace.index(f"compose.start({TASK_PROCESSOR})") < rig.trace.index("api.delete_organisation")


def test_f8_the_task_processor_comes_back_even_when_the_organisation_is_kept():
    rig = FaultRig("F8", keep=True, compute_timeout_s=5.0)
    rig.api.results = [pending_results()]
    rig.api.exposures = [pending_exposures()]
    _, obs = rig.run()
    assert rig.compose.calls == [("stop", TASK_PROCESSOR), ("start", TASK_PROCESSOR)]  # --keep keeps data, never a stopped service
    assert rig.api_calls("delete_organisation") == [] and obs.cleaned_up is False


def test_f8_a_service_that_was_not_running_is_left_alone():
    rig = FaultRig("F8")
    rig.compose.fail_stop = NotRunning("flagsmith-task-processor is not running")
    _, obs = rig.run()
    assert rig.compose.calls == [("stop", TASK_PROCESSOR)]  # we stopped nothing, so we start nothing
    assert "not running" in obs.fatal_error and obs.restore_error is None and obs.cleaned_up


def test_f8_a_stop_that_fails_still_tries_to_start_again():
    rig = FaultRig("F8")
    rig.compose.fail_stop = ControlError("timeout")  # the container may have stopped anyway
    _, obs = rig.run()
    assert rig.compose.calls == [("stop", TASK_PROCESSOR), ("start", TASK_PROCESSOR)]
    assert "timeout" in obs.fatal_error and rig.api.args_of("refresh_results") == []


def test_f8_a_start_that_fails_is_recorded_and_cleanup_still_runs():
    rig = FaultRig("F8")
    rig.compose.fail_start = ControlError("docker is gone")
    _, obs = rig.run()
    assert "docker is gone" in obs.restore_error
    assert obs.cleaned_up and obs.fatal_error is None


def test_f8_not_requested_never_touches_compose():
    rig = FaultRig("F1")
    rig.run()
    assert rig.compose.calls == []


def test_f9_no_warehouse_connection_is_created_and_the_list_is_read():
    rig = FaultRig("F9")
    _, obs = rig.run()
    assert rig.api_calls("create_warehouse_connection") == []
    assert rig.api_calls("list_warehouse_connections") == [((ENV_KEY,), {})]
    assert obs.connection is None and obs.fatal_error is None
    assert rig.api_calls("create_feature") == [] and rig.sdk.tracked == []  # nothing is built on a missing warehouse


def test_f10_the_canary_batch_holds_invalid_events():
    rig = FaultRig("F10")
    rig.run()
    assert rig.canary_extra == [{"invalid": True}]


def test_faults_combine():
    rig = FaultRig("F1", "F5")
    rig.run()
    assert rig.api_calls("create_metric")[0][0][2] == "Calc_Done"
    assert all(i.endswith("_alt") for _, i in rig.sdk.tracked)


# ---- the invalid canary batch and raw ingest, against a fake HTTP session -------------------------


def test_the_invalid_canary_batch_has_three_events():
    body = {"accepted": 1, "rejected": [{"index": 1, "error": "Timestamp is older than 10 days."}, {"index": 2, "error": "Ensure this field has no more than 256 characters."}]}
    session = canary_session(202, body)
    result = send_canary(EVENTS, ENV_KEY, "ab12cd34", session=session, invalid=True)
    (call,) = session.calls
    sent = call.json["events"]
    assert len(sent) == 3
    assert sent[0]["event"] == "expcheck_canary"
    assert time.time() * 1000 - sent[1]["timestamp"] >= 11 * 86400 * 1000 - 60_000  # 11 days old, the limit is 10
    assert len(sent[2]["event"]) == 300  # the limit is 256
    assert result.status == 202 and result.accepted == 1 and len(result.rejected) == 2


def test_the_default_canary_batch_is_one_valid_event():
    session = canary_session(202, {"accepted": 1, "rejected": []})
    send_canary(EVENTS, ENV_KEY, "ab12cd34", session=session)
    assert len(session.calls[0].json["events"]) == 1


def test_post_events_posts_the_batch_and_reads_the_reply():
    session = canary_session(202, {"accepted": 2, "rejected": []})
    result = post_events(EVENTS, ENV_KEY, [{"event": "a"}, {"event": "b"}], session=session)
    (call,) = session.calls
    assert (call.method, call.url) == ("POST", "http://localhost:8000/api/v1/events")
    assert call.json == {"events": [{"event": "a"}, {"event": "b"}]}
    assert call.headers["X-Environment-Key"] == ENV_KEY
    assert (result.status, result.accepted, result.rejected) == (202, 2, ())


def test_refused_means_the_ingest_route_said_no_or_did_not_answer():
    assert refused(CanaryResult(None, None, (), "ConnectionError"))  # nothing came back
    for status in (400, 401, 403, 404, 500):
        assert refused(CanaryResult(status, None, ("no",), None))
    assert not refused(CanaryResult(202, 1, (), None))
    assert not refused(CanaryResult(302, None, (), None))  # the SDK counts anything below 400 as delivered
    assert not refused(None)  # no canary was sent, so there is no refusal to read


def test_post_events_never_raises_and_keeps_the_key_out_of_the_error():
    session = canary_session(403, {"detail": f"bad key {ENV_KEY}"})
    result = post_events(EVENTS, ENV_KEY, [{"event": "a"}], session=session)
    assert result.status == 403 and ENV_KEY not in " ".join(result.rejected)


# ---- the compose control -----------------------------------------------------------------------


class FakeRun:
    """subprocess.run stand-in: answers from a script, the last answer repeats."""

    def __init__(self, *answers: SimpleNamespace) -> None:
        self.answers = list(answers) or [SimpleNamespace(returncode=0, stdout="abc123\n", stderr="")]
        self.calls: list[tuple[list, dict]] = []

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def proc(stdout="", returncode=0, stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


PATH = r"D:\My Folder\compose.yml"


def control(run, **kw):
    sleeps: list[float] = []
    kw.setdefault("which", lambda name: r"C:\docker\docker.exe")
    return ComposeControl(PATH, run=run, sleep=sleeps.append, **kw), sleeps


def test_compose_commands_are_argv_lists():
    run = FakeRun()
    cc, _ = control(run)
    cc.stop(TASK_PROCESSOR)
    assert run.calls, "nothing ran"
    for argv, kw in run.calls:
        assert isinstance(argv, list) and not kw.get("shell")
        assert argv[:2] == [r"C:\docker\docker.exe", "compose"]
        assert argv[argv.index("-f") + 1] == PATH  # a path with a space stays one element
        assert kw.get("timeout")
    assert [argv[argv.index(PATH) + 1 :] for argv, _ in run.calls] == [["ps", "--status", "running", "-q", TASK_PROCESSOR], ["stop", TASK_PROCESSOR]]


def test_compose_refuses_any_other_service():
    run = FakeRun()
    cc, _ = control(run)
    for service in ("postgres", "flagsmith", "", "flagsmith-task-processor; rm -rf /"):
        with pytest.raises(ValueError):
            cc.stop(service)
        with pytest.raises(ValueError):
            cc.start(service)
    assert run.calls == []


def test_compose_will_not_stop_a_service_that_is_not_running():
    run = FakeRun(proc(""))
    cc, _ = control(run)
    with pytest.raises(ControlError, match="not running"):
        cc.stop(TASK_PROCESSOR)
    assert len(run.calls) == 1  # only the check ran


def test_compose_start_waits_until_the_service_runs_again():
    run = FakeRun(proc(""), proc(""), proc(""), proc("abc\n"))  # start, then two empty ps answers, then a container id
    cc, sleeps = control(run)
    cc.start(TASK_PROCESSOR)
    tails = [argv[argv.index(PATH) + 1 :] for argv, _ in run.calls]
    assert tails[0] == ["start", TASK_PROCESSOR] and len(tails) == 4 and all(t[0] == "ps" for t in tails[1:])
    assert sleeps == [1.0, 1.0]


def test_compose_start_gives_up_when_the_service_never_returns():
    run = FakeRun(proc("x"), *([proc("")] * 3))
    cc, sleeps = control(run, start_wait_s=3.0)
    with pytest.raises(ControlError, match="did not come back"):
        cc.start(TASK_PROCESSOR)
    assert sum(sleeps) == 3.0


def test_compose_reports_a_docker_failure_with_its_text():
    cc, _ = control(FakeRun(proc("", returncode=1, stderr="no such file: compose.yml")))
    with pytest.raises(ControlError, match="no such file"):
        cc.stop(TASK_PROCESSOR)


def test_compose_without_docker_on_the_path():
    cc, _ = control(FakeRun(), which=lambda name: None)
    with pytest.raises(ControlError, match="docker"):
        cc.stop(TASK_PROCESSOR)


def test_compose_a_docker_that_cannot_start_is_a_control_error():
    def broken(argv, **kw):
        raise PermissionError("access denied")

    cc, _ = control(broken)
    with pytest.raises(ControlError, match=r"could not run docker \(PermissionError\)"):
        cc.stop(TASK_PROCESSOR)


def test_compose_a_hung_docker_is_a_control_error():
    def hang(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 60)

    cc, _ = control(hang)
    with pytest.raises(ControlError, match="timed out"):
        cc.stop(TASK_PROCESSOR)


# ---- the self-test -------------------------------------------------------------------------------


class Script:
    """A scripted runner and diagnosis. The 'ledger' that run_selftest hands to evaluate is the inject tuple that ran."""

    def __init__(self, misses=(), control="pass", restore_error_on=(), fatal_on=(), instead=None) -> None:
        self.misses, self.control, self.restore_error_on, self.fatal_on = set(misses), control, set(restore_error_on), set(fatal_on)
        self.instead = instead or {}
        self.cfgs: list[ScenarioConfig] = []

    @property
    def ran(self) -> list[tuple[str, ...]]:
        return [cfg.inject for cfg in self.cfgs]

    def runner(self, cfg):
        self.cfgs.append(cfg)
        obs = Observation(server_version="2.295.2", elapsed_s=3.0, rest_calls=20, exposures_sent=400, conversions_sent=110, canary=CanaryResult(202, 1))
        fault = cfg.inject[0] if cfg.inject else None
        if fault in self.restore_error_on:
            obs.restore_error = "docker said no"
        if fault in self.fatal_on or (fault is None and self.control == "fatal"):
            obs.fatal_error = "AdapterMismatch: experiments/ answered HTTP 500"
        return cfg.inject, obs

    def evaluate(self, tag, obs):
        if tag == ():
            return {
                "pass": passing,
                "fail": lambda: failing(6, "event_name_case"),
                "skip": lambda: [*passing()[:7], hop(8, "SKIP")],
                "fatal": lambda: [hop(1, "PASS")] + [hop(n, "SKIP") for n in range(2, 9)],
            }[self.control]()
        fid = tag[0]
        if fid in self.instead:
            return self.instead[fid]
        return passing() if fid in self.misses else failing(FAULTS[fid].hop, FAULTS[fid].cause)


def selftest(script=None, *, compose=True, progress=None, allow_skip=False, **cfg):
    script = script or Script()
    config = ScenarioConfig(server=SERVER, events_url=EVENTS, token=TOKEN, compose_file=PATH if compose else None, **cfg)
    return script, run_selftest(config, script.runner, evaluate=script.evaluate, progress=progress, allow_skip=allow_skip)


def fault_block(text, fid):
    """The table line of one fault plus the indented note lines under it."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(f" {fid} "))
    block = [lines[start]]
    for line in lines[start + 1 :]:
        if not line.startswith("      "):
            break
        block.append(line)
    return "\n".join(block)


def test_selftest_runs_the_control_first_then_each_fault_alone():
    script, st = selftest()
    assert script.ran[0] == ()
    assert sorted(script.ran[1:]) == sorted((f"F{i}",) for i in range(1, 11))
    assert list(st.outcomes) == [f"F{i}" for i in range(1, 11)]  # reported in table order


def test_selftest_runs_the_compose_fault_last():
    script, _ = selftest()
    assert script.ran[-1] == ("F8",)
    assert script.ran[1:-1] == [(f"F{i}",) for i in (1, 2, 3, 4, 5, 6, 7, 9, 10)]


def test_selftest_keeps_the_scenario_and_changes_only_the_fault():
    script, _ = selftest(n=123, control_rate=0.3)
    assert {(c.n, c.control_rate, c.token, c.server, c.events_url, c.compose_file) for c in script.cfgs} == {(123, 0.3, TOKEN, SERVER, EVENTS, PATH)}


def test_selftest_ignores_faults_already_in_the_config():
    script = Script()
    run_selftest(ScenarioConfig(server=SERVER, events_url=EVENTS, token=TOKEN, inject=("F1", "F2"), compose_file=PATH), script.runner, evaluate=script.evaluate)
    assert script.ran[0] == () and all(len(ran) == 1 for ran in script.ran[1:])


def test_f8_without_a_compose_file_is_skipped_and_never_runs():
    script, st = selftest(compose=False)
    assert st.outcomes["F8"].status == "SKIP" and "--compose-file" in st.outcomes["F8"].note
    assert ("F8",) not in script.ran
    assert [o.status for fid, o in st.outcomes.items() if fid != "F8"] == ["caught"] * 9


def test_selftest_marks_a_fault_nobody_noticed_as_missed():
    _, st = selftest(Script(misses={"F6"}))
    assert {fid: o.status for fid, o in st.outcomes.items() if o.status != "caught"} == {"F6": "MISSED"}
    assert st.outcomes["F6"].results == passing() and st.outcomes["F6"].note == "got: every hop passed"


def test_a_miss_says_what_the_diagnosis_said_instead():
    _, st = selftest(Script(instead={"F3": failing(4, "evaluation_failed")}))  # the right hop, the wrong cause
    assert st.outcomes["F3"].status == "MISSED" and st.outcomes["F3"].note == "got: FAIL evaluation (evaluation_failed)"
    _, st = selftest(Script(instead={"F3": [*passing()[:7], hop(8, "SKIP")]}))
    assert st.outcomes["F3"].note == "got: no failure, skipped attribution"


def test_a_run_that_died_is_an_error_not_a_miss():
    _, st = selftest(Script(fatal_on={"F7"}, misses={"F7"}))
    assert st.outcomes["F7"].status == "ERROR" and "HTTP 500" in st.outcomes["F7"].note
    assert not any(o.status == "MISSED" for o in st.outcomes.values())


def test_a_run_that_died_after_the_fault_was_seen_still_counts_as_caught():
    _, st = selftest(Script(fatal_on={"F7"}))
    assert st.outcomes["F7"].status == "caught" and st.outcomes["F7"].note == ""


def test_selftest_stops_when_the_control_fails():
    script, st = selftest(Script(control="fail"))
    assert script.ran == [()] and st.outcomes == {} and "did not pass" in st.aborted
    assert selftest_exit_code(st) == 1 and selftest_exit_code(st, allow_skip=True) == 1


def test_selftest_stops_when_the_control_cannot_be_judged():
    script, st = selftest(Script(control="skip"))
    assert script.ran == [()] and st.outcomes == {} and "could not be fully judged" in st.aborted
    assert selftest_exit_code(st) == 2 and selftest_exit_code(st, allow_skip=True) == 2  # never fine


def test_selftest_stops_when_the_control_run_died():
    script, st = selftest(Script(control="fatal"), allow_skip=True)
    assert script.ran == [()] and "HTTP 500" in st.aborted
    assert selftest_exit_code(st) == 2


def test_selftest_reports_a_task_processor_that_did_not_come_back():
    _, st = selftest(Script(restore_error_on={"F8"}))
    assert st.restore_error == "docker said no" and st.outcomes["F8"].status == "caught"
    assert selftest_exit_code(st) == 2
    text = render_selftest(st)
    assert "docker said no" in text and "start flagsmith-task-processor" in text and PATH in text
    assert text.index("docker said no") < text.index("result:")


def test_selftest_totals_and_progress():
    lines: list[str] = []
    _, st = selftest(progress=lines.append)
    assert st.server == SERVER and st.server_version == "2.295.2" and st.compose_file == PATH
    assert (st.rest_calls, st.events_sent, st.duration_s) == (11 * 20, 11 * 511, 11 * 3.0)
    assert st.scenario == {"n": 400, "control_rate": 0.2, "treatment_rate": 0.35}
    assert lines[0].startswith("control") and sum(1 for line in lines if re.match(r"F\d+:", line)) == 10 and len(lines) == 11


def test_selftest_uses_the_real_diagnosis_by_default():
    assert inspect.signature(run_selftest).parameters["evaluate"].default is evaluate_hops


def test_selftest_exit_codes():
    assert selftest_exit_code(selftest()[1]) == 0
    assert selftest_exit_code(selftest(Script(misses={"F3"}))[1]) == 1
    skipped = selftest(compose=False)[1]
    assert selftest_exit_code(skipped) == 2 and selftest_exit_code(skipped, allow_skip=True) == 0
    assert selftest_exit_code(selftest(compose=False, allow_skip=True)[1]) == 0  # the flag can also travel inside the result
    both = selftest(Script(misses={"F3"}), compose=False)[1]
    assert selftest_exit_code(both, allow_skip=True) == 1  # a miss is never fine
    died = selftest(Script(fatal_on={"F7"}, misses={"F7"}))[1]
    assert selftest_exit_code(died) == 2 and selftest_exit_code(died, allow_skip=True) == 2  # could not judge: never fine
    assert selftest_exit_code(selftest(Script(restore_error_on={"F8"}, misses={"F3"}))[1]) == 1  # a miss outranks it


def test_selftest_table_clean():
    text = render_selftest(selftest()[1])
    lines = text.splitlines()
    assert lines[0] == "server http://localhost:8000   flagsmith 2.295.2"
    assert lines[1] == "self-test   N=400   control 20% / treatment 35%"
    assert " control  PASS  8/8 hops passed" in lines
    f1 = fault_block(text, "F1")
    assert f1.split()[:6] == ["F1", "caught", "hop", "6", "metric-name", "event_name_case"] and FAULTS["F1"].title in f1
    assert lines[-1] == "result: caught 10/10   33 s   exit 0"
    assert text.isascii() and len([line for line in lines if re.match(r" F\d+ ", line)]) == 10


def test_selftest_table_missed_and_skipped():
    text = render_selftest(selftest(Script(misses={"F6"}), compose=False)[1])
    f6 = fault_block(text, "F6")
    assert "MISSED" in f6 and "conversions_not_attributed" in f6 and "got: every hop passed" in f6
    f8 = fault_block(text, "F8")
    assert "SKIP" in f8 and "needs --compose-file" in f8
    assert text.splitlines()[-1] == "result: caught 8/10, missed 1, skipped 1   30 s   exit 1"


def test_selftest_table_error():
    text = render_selftest(selftest(Script(fatal_on={"F7"}, misses={"F7"}))[1])
    f7 = fault_block(text, "F7")
    assert "ERROR" in f7 and "HTTP 500" in f7
    assert text.splitlines()[-1] == "result: caught 9/10, errors 1   33 s   exit 2"


def test_selftest_table_aborted():
    text = render_selftest(selftest(Script(control="fail"))[1])
    lines = text.splitlines()
    assert " control  FAIL  7/8 hops passed" in lines
    assert any(line.startswith(" FAIL metric-name") for line in lines)  # the failing hop is shown
    assert "aborted: the control run did not pass, so no fault was injected" in text
    assert lines[-1] == "result: aborted   3 s   exit 1"
    assert not any(re.match(r" F\d+ ", line) for line in lines)


def test_selftest_json():
    _, st = selftest(Script(misses={"F6"}), compose=False)
    data = json.loads(render_selftest_json(st))
    assert data["version"] == 1 and data["server"] == SERVER and data["flagsmith_version"] == "2.295.2"
    assert [r["status"] for r in data["control"]] == ["PASS"] * 8
    assert [f["id"] for f in data["faults"]] == [f"F{i}" for i in range(1, 11)]
    f6 = next(f for f in data["faults"] if f["id"] == "F6")
    assert f6["status"] == "MISSED" and (f6["hop"], f6["cause"]) == (8, "conversions_not_attributed") and f6["title"] == FAULTS["F6"].title
    assert f6["note"] == "got: every hop passed" and f6["results"][7]["status"] == "PASS"
    assert data["summary"] == {"caught": 8, "missed": 1, "errors": 0, "skipped": 1}
    assert data["exit_code"] == 1 and data["aborted"] is None and data["restore_error"] is None and data["warnings"] == []
    assert data["scenario"] == {"n": 400, "control_rate": 0.2, "treatment_rate": 0.35}
    assert (data["rest_calls"], data["events_sent"], data["duration_s"]) == (200, 5110, 30.0)  # ten runs
    slow = json.loads(render_selftest_json(dataclasses.replace(st, duration_s=12.34, warnings=("warning: cleanup failed (x).",))))
    assert slow["duration_s"] == 12.3 and slow["warnings"] == ["warning: cleanup failed (x)."]  # one decimal; the warnings travel


def test_the_selftest_header_notes_a_server_version_it_was_not_tested_on():
    _, st = selftest()
    first = lambda version: render_selftest(dataclasses.replace(st, server_version=version)).splitlines()[0]  # noqa: E731
    assert first(None) == f"server {SERVER}   flagsmith unknown"
    assert "2.400.0 (expcheck was tested against" in first("2.400.0")


def test_selftest_json_aborted():
    data = json.loads(render_selftest_json(selftest(Script(control="fail"))[1]))
    assert data["faults"] == [] and "did not pass" in data["aborted"] and data["exit_code"] == 1
    assert data["summary"] == {"caught": 0, "missed": 0, "errors": 0, "skipped": 0}


def test_selftest_never_shows_the_secrets():
    _, st = selftest()
    st = dataclasses.replace(st, secrets=("tok-SECRET-123",), aborted="boom tok-SECRET-123", restore_error="tok-SECRET-123 again")
    text, data = render_selftest(st), render_selftest_json(st)
    assert "tok-SECRET-123" not in text and "tok-SECRET-123" not in data and "***" in text


def test_fault_outcome_defaults():
    assert FaultOutcome("caught", passing()).note == ""
    assert isinstance(selftest()[1], SelfTest)
