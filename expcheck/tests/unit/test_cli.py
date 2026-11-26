"""The `run` command on fakes: arguments, environment, exit codes, what goes where. No network."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from expcheck.api import TESTED_SERVER_VERSION, AdapterMismatch
from expcheck.cli import build_config, main, parse_args
from expcheck.compose import TASK_PROCESSOR, ControlError
from expcheck.scenario import CanaryResult
from tests.unit.fake_session import ENV_KEY, VERSION
from tests.unit.fakes import FakeApi, FakeClock, FakeCompose, FakeSdk, pending_exposures, pending_results

TOKEN = "tok-secret-123"
SRC = Path(__file__).resolve().parents[2] / "src"
GOOD_CANARY = CanaryResult(202, 1, (), None)
FAULT_IDS = [f"F{i}" for i in range(1, 11)]


class Rig:
    """`expcheck run` wired to a fake API, a fake SDK and a fake clock; `out` and `err` are the two streams."""

    def __init__(self, **env) -> None:
        self.trace: list[str] = []
        self.clock = FakeClock(self.trace)
        self.api = FakeApi(self.trace)
        self.sdk = FakeSdk(self.trace)
        self.api_args: list[tuple[tuple, dict]] = []
        self.out, self.err = io.StringIO(), io.StringIO()
        self.env = {"EXPCHECK_TOKEN": TOKEN, **env}
        self.canary_result = GOOD_CANARY
        self.compose = FakeCompose(self.trace)
        self.compose_paths: list[str] = []
        self.ingest_calls: list[list[dict]] = []

    def _api(self, *args, **kwargs):
        self.api_args.append((args, kwargs))
        return self.api

    def _compose(self, path):
        self.compose_paths.append(path)
        return self.compose

    def _ingest(self, events_url, env_key, events):
        self.ingest_calls.append(list(events))
        return CanaryResult(202, len(events), (), None)

    def main(self, *argv: str) -> int:
        return main(
            list(argv), api_factory=self._api, sdk_factory=lambda *a: self.sdk, sleep=self.clock.sleep, clock=self.clock,
            canary=lambda *a, **k: self.canary_result, compose_factory=self._compose, ingest=self._ingest,
            env=self.env, out=self.out, err=self.err,
        )  # fmt: skip

    @property
    def table(self) -> list[str]:
        return self.out.getvalue().splitlines()


def config(*argv: str, **env):
    return build_config(parse_args(["run", *argv]), {"EXPCHECK_TOKEN": "t", **env})


# -- arguments and environment ---------------------------------------------------------------


def test_cli_defaults_match_stock_compose():
    cfg = config()
    assert (cfg.server, cfg.events_url, cfg.n) == ("http://localhost:8000", "http://localhost:8000/api/", 400)
    assert (cfg.control_rate, cfg.treatment_rate) == (0.2, 0.35)
    assert (cfg.keep, cfg.allow_remote, cfg.compute_timeout_s, cfg.inject, cfg.compose_file) == (False, (), 90.0, (), None)
    assert cfg.token == "t"


def test_cli_events_url_follows_server():
    assert config("--server", "http://localhost:9000").events_url == "http://localhost:9000/api/"
    assert config("--server", "http://localhost:9000/").server == "http://localhost:9000"


def test_events_url_always_ends_in_one_slash_because_the_sdk_appends_to_it():
    assert config("--events-url", "http://localhost:9100/api").events_url == "http://localhost:9100/api/"
    assert config("--events-url", "http://localhost:9100/api//").events_url == "http://localhost:9100/api/"


def test_server_and_events_url_come_from_the_environment_and_flags_win():
    env = {"EXPCHECK_SERVER": "http://localhost:9000", "EXPCHECK_EVENTS_URL": "http://localhost:9100/api/"}
    cfg = config(**env)
    assert (cfg.server, cfg.events_url) == ("http://localhost:9000", "http://localhost:9100/api/")
    cfg = config("--server", "http://localhost:7000", "--events-url", "http://localhost:7100/api/", **env)
    assert (cfg.server, cfg.events_url) == ("http://localhost:7000", "http://localhost:7100/api/")
    assert config(EXPCHECK_SERVER="http://localhost:9000").events_url == "http://localhost:9000/api/"


def test_cli_aa_sets_equal_rates():
    cfg = config("--aa")
    assert cfg.treatment_rate == cfg.control_rate == 0.2
    cfg = config("--aa", "--control-rate", "0.3")
    assert cfg.treatment_rate == cfg.control_rate == 0.3


def test_aa_and_a_treatment_rate_are_mutually_exclusive():
    with pytest.raises(SystemExit) as stop:
        parse_args(["run", "--aa", "--treatment-rate", "0.5"])
    assert stop.value.code == 2


def test_cli_keep_flag_reaches_config():
    assert config("--keep").keep is True
    assert config("--allow-remote", "a.example", "--allow-remote", "b.example").allow_remote == ("a.example", "b.example")
    assert config("--timeout", "12.5").compute_timeout_s == 12.5
    assert config("--n", "10000").n == 10000


@pytest.mark.parametrize(
    "bad",
    [
        ["--n", "0"], ["--n", "10001"], ["--n", "many"], ["--n", "2.5"], ["--n", "nan"],
        ["--control-rate", "1.5"], ["--control-rate", "nan"], ["--treatment-rate", "-0.1"],
        ["--timeout", "0"], ["--timeout", "soon"], ["--timeout", "inf"],
    ],
)  # fmt: skip
def test_out_of_range_numbers_are_argument_errors(bad):
    with pytest.raises(SystemExit) as stop:
        parse_args(["run", *bad])
    assert stop.value.code == 2


def test_cli_token_only_from_env(capsys):
    with pytest.raises(SystemExit) as stop:
        parse_args(["run", "--token", "x"])
    assert stop.value.code == 2 and "--token" in capsys.readouterr().err
    rig = Rig()
    rig.env = {}
    assert rig.main("run") == 2
    assert "EXPCHECK_TOKEN" in rig.err.getvalue() and rig.api_args == [] and rig.out.getvalue() == ""
    rig.env = {"EXPCHECK_TOKEN": "   "}
    assert rig.main("run") == 2


def test_the_token_goes_to_the_api_client_and_nowhere_else():
    rig = Rig()
    assert rig.main("run") == 0
    (args, kwargs), = rig.api_args  # noqa: E203
    assert args == ("http://localhost:8000", TOKEN) and kwargs == {"allow_remote": ()}
    assert TOKEN not in rig.out.getvalue() + rig.err.getvalue()


def test_a_command_is_required(capsys):
    with pytest.raises(SystemExit) as stop:
        parse_args([])
    assert stop.value.code == 2


# -- the write guard --------------------------------------------------------------------------


def test_cli_remote_server_refused_exit_2():
    rig = Rig()
    assert rig.main("run", "--server", "https://flags.example.com") == 2
    assert "--allow-remote flags.example.com" in rig.err.getvalue()
    assert rig.api.calls == 0 and rig.out.getvalue() == ""


def test_allow_remote_names_exactly_one_host():
    rig = Rig()
    assert rig.main("run", "--server", "https://flags.example.com", "--allow-remote", "flags.example.com") == 0
    assert rig.api_args[0][1]["allow_remote"] == ("flags.example.com",)
    other = Rig()
    assert other.main("run", "--server", "https://flags.example.com", "--allow-remote", "elsewhere.example.com") == 2
    assert other.api.calls == 0


def test_flagsmith_cloud_is_refused_even_when_allowed():
    rig = Rig()
    assert rig.main("run", "--server", "https://api.flagsmith.com", "--allow-remote", "api.flagsmith.com") == 2
    assert "Flagsmith Cloud" in rig.err.getvalue() and rig.api.calls == 0


def test_a_server_without_a_scheme_is_refused_before_any_call():
    rig = Rig()
    assert rig.main("run", "--server", "localhost:8000") == 2
    assert "http" in rig.err.getvalue() and rig.api.calls == 0


# -- a whole run on fakes -----------------------------------------------------------------------


def test_cli_clean_run_with_fakes_exits_0():
    rig = Rig()
    assert rig.main("run") == 0
    assert rig.table[-1].startswith("result: PASS (9/9)") and rig.table[-1].endswith("exit 0")
    assert rig.table[0] == f"server http://localhost:8000   flagsmith {VERSION}"
    assert rig.table[1] == "scenario known-lift   N=400   control 20% / treatment 35%"
    assert rig.err.getvalue() == ""
    assert len(rig.api.args_of("delete_organisation")) == 1


def test_the_aa_scenario_is_named_in_the_report():
    rig = Rig()
    rig.main("run", "--aa")
    assert rig.table[1] == "scenario a/a   N=400   control 20% / treatment 20%"


def test_json_prints_only_json_on_stdout():
    rig = Rig()
    assert rig.main("run", "--json") == 0
    data = json.loads(rig.out.getvalue())
    assert data["version"] == 1 and data["exit_code"] == 0 and data["summary"] == {"passed": 9, "failed": 0, "skipped": 0}
    assert data["scenario"] == {"name": "known-lift", "n": 400, "control_rate": 0.2, "treatment_rate": 0.35, "inject": []}
    assert data["flagsmith_version"] == VERSION and data["rest_calls"] == rig.api.calls and data["events_sent"] == 511
    assert data["duration_s"] == 0.0 and TOKEN not in rig.out.getvalue()


def test_a_failed_hop_exits_1():
    rig = Rig()
    rig.api.connection_status = "pending_connection"
    assert rig.main("run") == 1
    assert " FAIL warehouse" in rig.out.getvalue() and rig.table[-1].startswith("result: FAIL")
    assert rig.err.getvalue() == ""


def test_skips_exit_2_unless_allowed():
    rig = Rig()
    rig.api.results_refresh = [429]
    assert rig.main("run") == 2
    assert " SKIP compute" in rig.out.getvalue() and rig.table[-1].endswith("exit 2")
    rig = Rig()
    rig.api.results_refresh = [429]
    assert rig.main("run", "--allow-skip") == 0 and rig.table[-1].endswith("exit 0")


def test_the_token_is_redacted_when_it_reaches_the_report():
    rig = Rig()
    rig.api.probe_result = (200, None, f"{TOKEN}-version")  # a hostile server echoing the token in the version header
    rig.main("run")
    shown = rig.out.getvalue() + rig.err.getvalue()
    assert TOKEN not in shown and "***" in shown


def test_the_disposable_environments_key_is_redacted_too():
    rig = Rig()
    rig.canary_result = CanaryResult(202, 0, (f"rejected for {ENV_KEY}",), None)  # a server text that echoes the key
    rig.main("run")
    shown = rig.out.getvalue() + rig.err.getvalue()
    assert "rejected for ***" in shown and ENV_KEY not in shown


# -- run-level errors: exit 2, stdout stays the report ------------------------------------------


def test_adapter_mismatch_exits_2_with_server_version():
    rig = Rig()
    rig.api.probe_result = (200, None, "2.300.1")
    rig.api.raises["create_organisation"] = AdapterMismatch("/api/v1/organisations/", 404, "not found")
    assert rig.main("run") == 2
    err = rig.err.getvalue()
    assert "REST shape changed" in err and "/api/v1/organisations/" in err and "HTTP 404" in err
    assert "2.300.1" in err and TESTED_SERVER_VERSION in err
    assert " PASS instance" in rig.out.getvalue() and " SKIP warehouse     not observed" in rig.out.getvalue()
    assert rig.table[-1].endswith("exit 2")


def test_lost_contact_is_not_reported_as_a_shape_change():
    rig = Rig()
    rig.api.raises["create_feature"] = AdapterMismatch("/api/v1/projects/<id>/features/", None, "ConnectionError")
    assert rig.main("run") == 2
    assert "lost contact" in rig.err.getvalue() and "REST shape changed" not in rig.err.getvalue()
    assert len(rig.api.args_of("delete_organisation")) == 1  # cleanup still ran


def test_a_fatal_error_exits_2_even_with_allow_skip():
    rig = Rig()
    rig.api.raises["create_feature"] = RuntimeError("boom")
    assert rig.main("run", "--allow-skip") == 2
    assert "the run stopped early: RuntimeError: boom" in rig.err.getvalue()
    assert rig.table[-1].endswith("exit 2")


def test_interrupt_exits_2_after_cleanup():
    rig = Rig()
    rig.sdk.fail = lambda index: KeyboardInterrupt() if index == 3 else None
    assert rig.main("run") == 2
    assert rig.err.getvalue().startswith("interrupted;") and rig.out.getvalue() == ""
    assert len(rig.api.args_of("delete_organisation")) == 1


def test_keep_leaves_the_organisation_and_says_so():
    rig = Rig()
    assert rig.main("run", "--keep") == 0
    name = rig.api.args_of("create_organisation")[0][0][0]
    assert rig.api.args_of("delete_organisation") == []
    assert "--keep" in rig.err.getvalue() and name in rig.err.getvalue()


def test_cleanup_failure_is_a_warning_and_keeps_the_verdict():
    rig = Rig()
    rig.api.raises["delete_organisation"] = RuntimeError("nope")
    assert rig.main("run") == 0
    name = rig.api.args_of("create_organisation")[0][0][0]
    err = rig.err.getvalue()
    assert err.startswith("warning: cleanup failed") and "RuntimeError: nope" in err and name in err


# -- fault injection ---------------------------------------------------------------------------


def compose_file(tmp_path) -> str:
    path = tmp_path / "compose.yml"
    path.write_text("services: {}\n")
    return str(path)


def test_inject_and_compose_file_reach_the_config():
    cfg = config("--inject", "F1,F8", "--compose-file", r"D:\My Folder\compose.yml")
    assert cfg.inject == ("F1", "F8") and cfg.compose_file == r"D:\My Folder\compose.yml"
    assert config("--inject", " f3 ").inject == ("F3",)


def test_the_compose_file_comes_from_the_environment_and_the_flag_wins():
    assert config(EXPCHECK_COMPOSE_FILE="a.yml").compose_file == "a.yml"
    assert config("--compose-file", "b.yml", EXPCHECK_COMPOSE_FILE="a.yml").compose_file == "b.yml"
    assert config(EXPCHECK_COMPOSE_FILE="  ").compose_file is None


def test_inject_all_is_the_selftest_not_a_fault_list():
    assert config("--inject", "all").inject == ()


@pytest.mark.parametrize("spec", ["F99", "F1,F99", "", "all,F1", "F1,,F2"])
def test_an_unknown_fault_is_a_usage_error_that_lists_the_valid_ids(spec):
    rig = Rig()
    assert rig.main("run", "--inject", spec) == 2
    assert all(fid in rig.err.getvalue() for fid in FAULT_IDS) and rig.api_args == [] and rig.out.getvalue() == ""


def test_one_injected_fault_is_one_failing_run():
    rig = Rig()
    assert rig.main("run", "--inject", "F1") == 1
    assert rig.table[1] == "scenario known-lift   N=400   control 20% / treatment 35%   inject F1"
    assert " FAIL metric-name" in rig.out.getvalue() and rig.table[-1].endswith("exit 1")
    assert len(rig.api.args_of("create_organisation")) == 1 and rig.compose.calls == []


def test_faults_combine_in_one_run():
    rig = Rig()
    rig.main("run", "--inject", "F1,F5", "--json")
    assert json.loads(rig.out.getvalue())["scenario"]["inject"] == ["F1", "F5"]
    assert len(rig.api.args_of("create_organisation")) == 1


def test_f8_needs_a_compose_file():
    rig = Rig()
    assert rig.main("run", "--inject", "F8") == 2
    assert "--compose-file" in rig.err.getvalue() and rig.api.calls == 0 and rig.compose_paths == []


def test_a_compose_file_that_does_not_exist_is_a_usage_error(tmp_path):
    missing = str(tmp_path / "missing.yml")
    for spec in ("F8", "all"):
        rig = Rig()
        assert rig.main("run", "--inject", spec, "--compose-file", missing) == 2
        assert "missing.yml" in rig.err.getvalue() and rig.api.calls == 0 and rig.out.getvalue() == ""


def test_f8_goes_through_the_compose_control(tmp_path):
    rig = Rig()
    rig.api.results, rig.api.exposures = [pending_results()], [pending_exposures()]
    path = compose_file(tmp_path)
    assert rig.main("run", "--inject", "F8", "--compose-file", path, "--timeout", "5") == 1
    assert rig.compose_paths == [path] and rig.compose.calls == [("stop", TASK_PROCESSOR), ("start", TASK_PROCESSOR)]
    assert " FAIL compute" in rig.out.getvalue() and rig.err.getvalue() == ""


def test_the_compose_control_is_built_only_when_a_fault_needs_it(tmp_path):
    rig = Rig()
    rig.main("run", "--inject", "F1", "--compose-file", compose_file(tmp_path))
    assert rig.compose_paths == []


def test_a_task_processor_that_does_not_come_back_is_reported_with_the_fix(tmp_path):
    rig = Rig()
    rig.compose.fail_start = ControlError("docker is gone")
    path = compose_file(tmp_path)
    rig.main("run", "--inject", "F8", "--compose-file", path)
    err = rig.err.getvalue()
    assert "docker is gone" in err and f"start {TASK_PROCESSOR}" in err and path in err


def test_inject_all_runs_the_control_and_every_fault_alone(tmp_path):
    rig = Rig(EXPCHECK_COMPOSE_FILE=compose_file(tmp_path))
    assert rig.main("run", "--inject", "all", "--timeout", "5") == 1  # the fakes cannot play every fault, so some are missed
    assert len(rig.api.args_of("create_organisation")) == 11 and len(rig.api.args_of("delete_organisation")) == 11
    assert rig.table[1] == "self-test   N=400   control 20% / treatment 35%"
    assert len(re.findall(r"^ F\d+ ", rig.out.getvalue(), re.M)) == 10 and " caught " in rig.out.getvalue()
    assert rig.compose.calls == [("stop", TASK_PROCESSOR), ("start", TASK_PROCESSOR)]
    progress = rig.err.getvalue().splitlines()
    assert progress[0].startswith("control") and len(progress) == 11


def test_inject_all_json_keeps_stdout_clean(tmp_path):
    rig = Rig(EXPCHECK_COMPOSE_FILE=compose_file(tmp_path))
    rig.main("run", "--inject", "all", "--json")
    data = json.loads(rig.out.getvalue())
    assert data["version"] == 1 and [f["id"] for f in data["faults"]] == FAULT_IDS
    assert len(rig.err.getvalue().splitlines()) == 11


def test_inject_all_without_a_compose_file_skips_f8():
    rig = Rig()
    rig.main("run", "--inject", "all")
    assert len(rig.api.args_of("create_organisation")) == 10 and rig.compose_paths == []
    assert re.search(r"^ F8 +SKIP", rig.out.getvalue(), re.M) and "needs --compose-file" in rig.out.getvalue()


@pytest.mark.parametrize("spec", ["ALL", " All "])
def test_inject_all_is_the_selftest_in_any_case(spec):
    rig = Rig()
    rig.main("run", "--inject", spec)
    assert rig.table[1].startswith("self-test") and len(rig.api.args_of("create_organisation")) == 10


def test_f6_conversions_go_through_the_ingest_the_caller_supplied():
    rig = Rig()
    rig.main("run", "--inject", "F6")
    assert rig.ingest_calls and rig.sdk.tracked == []  # the SDK has no timestamp parameter, so F6 bypasses it


def test_the_selftest_uses_the_same_ingest():
    rig = Rig()
    rig.main("run", "--inject", "all")
    assert rig.ingest_calls  # F6 ran inside the self-test


def test_allow_skip_reaches_the_selftest(monkeypatch):
    import expcheck.cli as cli

    real, seen = cli.run_selftest, []

    def spy(*args, **kwargs):
        seen.append(kwargs.get("allow_skip"))
        return real(*args, **kwargs)

    monkeypatch.setattr(cli, "run_selftest", spy)
    Rig().main("run", "--inject", "all")
    Rig().main("run", "--inject", "all", "--allow-skip")
    assert seen == [False, True]


def test_inject_all_refuses_keep():
    rig = Rig()
    assert rig.main("run", "--inject", "all", "--keep") == 2
    assert "--keep" in rig.err.getvalue() and rig.api.calls == 0


def test_a_failing_control_stops_the_selftest():
    rig = Rig()
    rig.api.connection_status = "pending_connection"
    assert rig.main("run", "--inject", "all") == 1
    assert "aborted: the control run did not pass" in rig.out.getvalue() and len(rig.api.args_of("create_organisation")) == 1
    assert rig.table[-1].startswith("result: aborted") and rig.table[-1].endswith("exit 1")


def test_the_selftest_never_shows_the_token():
    rig = Rig()
    rig.api.probe_result = (200, None, f"{TOKEN}-version")
    rig.main("run", "--inject", "all")
    shown = rig.out.getvalue() + rig.err.getvalue()
    assert TOKEN not in shown and "***" in shown


def test_the_selftest_redacts_the_environment_key_too():
    rig = Rig()
    rig.canary_result = CanaryResult(202, 0, (f"rejected for {ENV_KEY}",), None)
    rig.main("run", "--inject", "all")
    assert "rejected for ***" in rig.out.getvalue() and ENV_KEY not in rig.out.getvalue() + rig.err.getvalue()


def test_the_selftest_interrupt_exits_2_after_cleanup():
    rig = Rig()
    rig.sdk.fail = lambda index: KeyboardInterrupt() if index == 3 else None
    assert rig.main("run", "--inject", "all") == 2
    assert rig.err.getvalue().startswith("interrupted;") and rig.out.getvalue() == ""
    assert len(rig.api.args_of("delete_organisation")) == 1


def test_the_selftest_obeys_the_write_guard():
    rig = Rig()
    assert rig.main("run", "--inject", "all", "--server", "https://flags.example.com") == 2
    assert "refused" in rig.err.getvalue() and rig.api.calls == 0


def test_a_cleanup_failure_during_the_selftest_is_a_warning_that_names_the_organisation():
    rig = Rig()
    rig.api.raises["delete_organisation"] = RuntimeError("nope")
    rig.main("run", "--inject", "all")
    name = rig.api.args_of("create_organisation")[0][0][0]
    out = rig.out.getvalue()
    assert "warning: cleanup failed" in out and name in out and "RuntimeError: nope" in out


def test_python_dash_m_expcheck_runs(tmp_path):
    # a scratch cwd: a ./.expcheck.env in the working folder would hand `run` a token and start a live run
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    done = subprocess.run([sys.executable, "-m", "expcheck", "run", "--help"], capture_output=True, text=True, env=env, timeout=60, cwd=tmp_path)
    assert done.returncode == 0 and "--allow-remote" in done.stdout and "EXPCHECK_TOKEN" in done.stdout
    assert "--inject SPEC" in done.stdout and "--compose-file PATH" in done.stdout
    assert "EXPCHECK_COMPOSE_FILE default for --compose-file" in done.stdout  # the environment section lists it too
    missing = subprocess.run([sys.executable, "-m", "expcheck", "run"], capture_output=True, text=True, env={**env, "EXPCHECK_TOKEN": ""}, timeout=60, cwd=tmp_path)
    assert missing.returncode == 2 and "EXPCHECK_TOKEN" in missing.stderr
