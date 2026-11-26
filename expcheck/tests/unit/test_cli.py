"""The `run` command on fakes: arguments, environment, exit codes, what goes where. No network."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from expcheck.api import TESTED_SERVER_VERSION, AdapterMismatch
from expcheck.cli import build_config, main, parse_args
from expcheck.scenario import CanaryResult
from tests.unit.fake_session import ENV_KEY, VERSION
from tests.unit.fakes import FakeApi, FakeClock, FakeSdk

TOKEN = "tok-secret-123"
SRC = Path(__file__).resolve().parents[2] / "src"
GOOD_CANARY = CanaryResult(202, 1, (), None)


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

    def _api(self, *args, **kwargs):
        self.api_args.append((args, kwargs))
        return self.api

    def main(self, *argv: str) -> int:
        return main(
            list(argv), api_factory=self._api, sdk_factory=lambda *a: self.sdk, sleep=self.clock.sleep, clock=self.clock,
            canary=lambda *a: self.canary_result, env=self.env, out=self.out, err=self.err,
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
    assert (cfg.keep, cfg.allow_remote, cfg.compute_timeout_s, cfg.inject) == (False, (), 90.0, ())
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
    assert rig.table[-1].startswith("result: PASS (8/8)") and rig.table[-1].endswith("exit 0")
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
    assert data["version"] == 1 and data["exit_code"] == 0 and data["summary"] == {"passed": 8, "failed": 0, "skipped": 0}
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


def test_python_dash_m_expcheck_runs():
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    done = subprocess.run([sys.executable, "-m", "expcheck", "run", "--help"], capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 0 and "--allow-remote" in done.stdout and "EXPCHECK_TOKEN" in done.stdout
    missing = subprocess.run([sys.executable, "-m", "expcheck", "run"], capture_output=True, text=True, env={**env, "EXPCHECK_TOKEN": ""}, timeout=60)
    assert missing.returncode == 2 and "EXPCHECK_TOKEN" in missing.stderr
