import io
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from expcheck.api import AdapterMismatch, Registration, register_user
from expcheck.bootstrap import TOKEN_FILE, bootstrap, read_token, write_token
from expcheck.cli import main
from expcheck.safety import SafetyError
from tests.unit.fake_session import FakeResponse, FakeSession, fixture

SERVER = "http://localhost:8000"
NEW = "tok-new-0123456789"
OLD = "tok-old-0123456789"
EMAIL = "expcheck_0a1b2c3d4e@example.com"
PASSWORD = "Pw-0123456789abcdef-Aa1!"


def registration_session() -> FakeSession:
    return FakeSession("register")


# ---- the one REST call -----------------------------------------------------------------------------


def test_register_user_posts_one_registration_and_returns_the_token_and_the_login():
    session = registration_session()
    reg = register_user(SERVER, session=session)
    (call,) = session.calls
    assert reg.token == fixture("register")["response"]["key"]
    assert (call.method, call.url) == ("POST", SERVER + "/api/v1/auth/users/")
    assert "Authorization" not in call.headers  # a header with no credentials makes the platform answer 401 before it looks at the route
    body = call.json
    assert body["email"].startswith("expcheck_") and body["email"].endswith("@example.com")
    assert body["password"] == body["re_password"] and len(body["password"]) >= 24
    assert (reg.email, reg.password) == (body["email"], body["password"])  # the login that was sent is the login handed back


def test_a_registration_shows_neither_the_token_nor_the_password_when_printed():
    reg = register_user(SERVER, session=registration_session())
    shown = repr(reg) + str(reg)
    assert reg.token not in shown and reg.password not in shown


def test_register_user_is_a_different_user_every_time():
    session = registration_session()
    register_user(SERVER, session=session)
    register_user(SERVER, session=session)
    first, second = (c.json for c in session.calls)
    assert first["email"] != second["email"] and first["password"] != second["password"]


def test_register_user_accepts_the_api_url_with_its_path():
    session = registration_session()
    register_user(SERVER + "/api/v1/", session=session)
    assert session.calls[0].url == SERVER + "/api/v1/auth/users/"


@pytest.mark.parametrize(("url", "allowed"), [("https://api.flagsmith.com", ()), ("https://api.flagsmith.com", ("api.flagsmith.com",)), ("https://flags.example.com", ())])
def test_register_user_refuses_cloud_and_unnamed_hosts_before_sending(url, allowed):
    session = registration_session()
    with pytest.raises(SafetyError):
        register_user(url, allow_remote=allowed, session=session)
    assert session.calls == []


def test_register_user_may_write_to_one_named_remote_host():
    session = registration_session()
    register_user("https://flags.example.com", allow_remote=("flags.example.com",), session=session)
    assert len(session.calls) == 1


@pytest.mark.parametrize("status", [400, 403, 404, 500])
def test_register_user_names_the_route_and_status_when_registration_fails(status):
    session = registration_session()
    session.respond("POST", "/api/v1/auth/users/", status, {"detail": "no"})
    with pytest.raises(AdapterMismatch) as err:
        register_user(SERVER, session=session)
    assert err.value.status == status and "/api/v1/auth/users/" in err.value.route


def test_register_user_never_repeats_the_password_it_sent():
    class Echo(FakeSession):
        def request(self, method, url, headers=None, json=None, timeout=None, **_):
            super().request(method, url, headers, json, timeout)
            return FakeResponse(400, None, text=f"password {json['password']} is too common")

    with pytest.raises(AdapterMismatch) as err:
        register_user(SERVER, session=Echo())
    assert "Pw-" not in str(err.value) and "too common" in str(err.value)


def test_register_user_keeps_a_long_error_page_short():
    session = registration_session()
    session.respond("POST", "/api/v1/auth/users/", 500, text="x" * 5000)
    with pytest.raises(AdapterMismatch) as err:
        register_user(SERVER, session=session)
    assert len(str(err.value)) < 300


def test_register_user_names_a_response_without_a_token():
    session = registration_session()
    session.respond("POST", "/api/v1/auth/users/", 201, {"email": "x"})
    with pytest.raises(AdapterMismatch) as err:
        register_user(SERVER, session=session)
    assert "token" in err.value.detail


def test_register_user_keeps_only_the_error_class_of_a_transport_failure():
    session = registration_session()
    session.fail_with(requests.ConnectionError("http://localhost:8000/?key=SECRET"))
    with pytest.raises(AdapterMismatch) as err:
        register_user(SERVER, session=session)
    assert err.value.status is None and "SECRET" not in str(err.value) and "ConnectionError" in str(err.value)


# ---- the token file --------------------------------------------------------------------------------


def test_the_token_file_is_git_ignored():
    ignore = (Path(__file__).resolve().parents[2] / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert TOKEN_FILE == ".expcheck.env" and TOKEN_FILE in ignore


@pytest.mark.parametrize("text", ["", "OTHER=1\n", "EXPCHECK_TOKEN=\n", "EXPCHECK_TOKEN=   \n", "# EXPCHECK_TOKEN=abc\n", "EXPCHECK_TOKEN_X=abc\n"])
def test_read_token_finds_nothing_in_a_file_without_a_token(tmp_path, text):
    path = tmp_path / ".expcheck.env"
    path.write_text(text, encoding="utf-8")
    assert read_token(str(path)) is None


def test_read_token_finds_nothing_in_a_missing_file(tmp_path):
    assert read_token(str(tmp_path / "missing")) is None


def test_read_token_reads_the_value_and_trims_it(tmp_path):
    path = tmp_path / ".expcheck.env"
    path.write_text("OTHER=1\r\nEXPCHECK_TOKEN = abc123 \r\n", encoding="utf-8")
    assert read_token(str(path)) == "abc123"


def test_write_token_replaces_the_file_and_a_reader_gets_the_token_back(tmp_path):
    path = str(tmp_path / ".expcheck.env")
    write_token(OLD * 2, path)  # longer than the next one: a write that does not truncate leaves the tail of this one behind
    write_token(NEW, path)
    assert Path(path).read_bytes() == f"EXPCHECK_TOKEN={NEW}\n".encode()  # LF on every platform: a shell that sources the file must not get a trailing CR
    assert read_token(path) == NEW


def test_write_token_with_a_login_adds_it_after_the_token_with_lf_line_ends(tmp_path):
    path = str(tmp_path / ".expcheck.env")
    write_token(NEW, path, EMAIL, PASSWORD)
    assert Path(path).read_bytes() == f"EXPCHECK_TOKEN={NEW}\nEXPCHECK_EMAIL={EMAIL}\nEXPCHECK_PASSWORD={PASSWORD}\n".encode()
    assert read_token(path) == NEW  # the login lines do not disturb the token reader


def test_a_token_written_over_a_login_file_leaves_no_login_behind(tmp_path):
    path = str(tmp_path / ".expcheck.env")
    write_token(OLD, path, EMAIL, PASSWORD)
    write_token(NEW, path)
    assert Path(path).read_bytes() == f"EXPCHECK_TOKEN={NEW}\n".encode()


def test_read_token_treats_a_file_it_cannot_decode_as_holding_no_token(tmp_path):
    path = tmp_path / ".expcheck.env"
    path.write_bytes("EXPCHECK_TOKEN=abc".encode("utf-16"))  # what `echo ... > file` makes in Windows PowerShell 5
    assert read_token(str(path)) is None


# ---- bootstrap -------------------------------------------------------------------------------------


class Server:
    """Stands in for the API client and the registration call; the token `accepted` is the one the instance knows."""

    def __init__(self, accepted=(), registers=NEW, fails=None):
        self.accepted, self.registers, self.fails = set(accepted), registers, fails
        self.clients, self.registered = [], []

    def api_factory(self, server, token, **kw):
        self.clients.append((server, token, kw))
        status = 200 if token in self.accepted else 401
        return SimpleNamespace(probe=lambda: (status, None, "2.295.2"))

    def register(self, server, allow_remote=()):
        self.registered.append((server, tuple(allow_remote)))
        if self.fails:
            raise self.fails
        return Registration(self.registers, EMAIL, PASSWORD)


def run_bootstrap(tmp_path, server: Server, url=SERVER, allow_remote=()):
    out, err = io.StringIO(), io.StringIO()
    path = str(tmp_path / ".expcheck.env")
    code = bootstrap(url, allow_remote, server.api_factory, server.register, out, err, path)
    return code, out.getvalue(), err.getvalue(), path


def test_bootstrap_registers_and_writes_the_token_without_printing_it(tmp_path):
    server = Server()
    code, out, err, path = run_bootstrap(tmp_path, server)
    assert code == 0 and read_token(path) == NEW
    assert "bootstrapped" in out and SERVER in out and ".expcheck.env" in out
    assert NEW not in out + err and PASSWORD not in out + err
    assert server.registered == [(SERVER, ())]


def test_bootstrap_saves_the_dashboard_login_beside_the_token_and_says_where(tmp_path):
    code, out, err, path = run_bootstrap(tmp_path, Server())
    assert Path(path).read_text(encoding="utf-8").splitlines() == [f"EXPCHECK_TOKEN={NEW}", f"EXPCHECK_EMAIL={EMAIL}", f"EXPCHECK_PASSWORD={PASSWORD}"]
    assert "sign in" in out and "dashboard" in out and "email and password" in out


def test_bootstrap_is_idempotent_when_the_instance_still_accepts_the_token(tmp_path):
    server = Server(accepted={OLD})
    write_token(OLD, str(tmp_path / ".expcheck.env"))
    code, out, err, path = run_bootstrap(tmp_path, server)
    assert code == 0 and "already bootstrapped" in out
    assert server.registered == [] and read_token(path) == OLD
    assert OLD not in out + err


def test_bootstrap_replaces_a_token_the_instance_has_forgotten(tmp_path):
    server = Server(accepted=set())  # the stack was reset with `docker compose down -v`
    write_token(OLD, str(tmp_path / ".expcheck.env"))
    code, out, err, path = run_bootstrap(tmp_path, server)
    assert code == 0 and read_token(path) == NEW and "bootstrapped" in out and "already" not in out


def test_bootstrap_only_reads_with_the_old_token(tmp_path):
    server = Server(accepted={OLD})
    write_token(OLD, str(tmp_path / ".expcheck.env"))
    run_bootstrap(tmp_path, server)
    assert server.clients == [(SERVER, OLD, {"read_only": True})]


def test_bootstrap_without_a_file_asks_the_instance_nothing_first(tmp_path):
    server = Server()
    run_bootstrap(tmp_path, server)
    assert server.clients == []


@pytest.mark.parametrize("url", ["https://api.flagsmith.com", "https://flags.example.com"])
def test_bootstrap_refuses_cloud_and_unnamed_hosts_and_writes_nothing(tmp_path, url):
    server = Server()
    code, out, err, path = run_bootstrap(tmp_path, server, url)
    assert code == 2 and "refused" in err
    assert server.registered == [] and server.clients == [] and not os.path.exists(path)


def test_bootstrap_may_write_to_one_named_remote_host(tmp_path):
    server = Server()
    code, *_ = run_bootstrap(tmp_path, server, "https://flags.example.com", allow_remote=("flags.example.com",))
    assert code == 0 and server.registered == [("https://flags.example.com", ("flags.example.com",))]


@pytest.mark.parametrize("status", [400, 403])
def test_bootstrap_says_what_to_do_when_the_instance_does_not_allow_registration(tmp_path, status):
    server = Server(fails=AdapterMismatch("/api/v1/auth/users/", status, "no"))
    code, out, err, path = run_bootstrap(tmp_path, server)
    assert code == 2 and f"HTTP {status}" in err and "Account" in err and "EXPCHECK_TOKEN" in err
    assert not os.path.exists(path)


def test_bootstrap_says_what_to_check_when_the_instance_is_unreachable(tmp_path):
    server = Server(fails=AdapterMismatch("/api/v1/auth/users/", None, "ConnectionError"))
    code, out, err, path = run_bootstrap(tmp_path, server)
    assert code == 2 and "--server" in err and "up" in err and not os.path.exists(path)


def test_bootstrap_says_so_when_the_token_cannot_be_written(tmp_path):
    out, err = io.StringIO(), io.StringIO()
    code = bootstrap(SERVER, (), Server().api_factory, Server().register, out, err, str(tmp_path))  # a directory, not a file
    assert code == 2 and "could not write" in err.getvalue() and NEW not in out.getvalue() + err.getvalue()


# ---- the command line ------------------------------------------------------------------------------


def call(*argv, **kw):
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), out=out, err=err, **kw)
    return code, out.getvalue(), err.getvalue()


def test_the_bootstrap_command_registers_and_writes_the_file_in_the_working_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    server = Server()
    code, out, err = call("bootstrap", "--server", SERVER, api_factory=server.api_factory, register=server.register, env={})
    assert code == 0 and read_token(str(tmp_path / ".expcheck.env")) == NEW and NEW not in out + err and PASSWORD not in out + err


def test_the_bootstrap_command_takes_the_server_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    server = Server()
    call("bootstrap", api_factory=server.api_factory, register=server.register, env={"EXPCHECK_SERVER": "http://127.0.0.1:9000/"})
    assert server.registered == [("http://127.0.0.1:9000", ())]


def test_the_bootstrap_command_passes_allow_remote_on(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    server = Server()
    code, *_ = call("bootstrap", "--server", "https://flags.example.com", "--allow-remote", "flags.example.com", api_factory=server.api_factory, register=server.register, env={})
    assert code == 0 and server.registered == [("https://flags.example.com", ("flags.example.com",))]


class Refusing:
    """An API factory that records the token it was given, then stops the command before it reads anything."""

    def __init__(self):
        self.tokens = []

    def __call__(self, server, token, **kw):
        self.tokens.append(token)
        raise SafetyError("stop here")


@pytest.fixture
def token_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("EXPCHECK_TOKEN", raising=False)
    monkeypatch.delenv("EXPCHECK_SERVER", raising=False)
    write_token(OLD, str(tmp_path / ".expcheck.env"))


@pytest.mark.parametrize("argv", [("run",), ("inspect", "--environment", "envkey")])
def test_run_and_inspect_use_the_token_file_when_the_environment_has_no_token(token_file, argv):
    api = Refusing()
    code, out, err = call(*argv, api_factory=api)
    assert api.tokens == [OLD] and code == 2 and OLD not in out + err


@pytest.mark.parametrize("argv", [("run",), ("inspect", "--environment", "envkey")])
def test_the_environment_token_wins_over_the_token_file(token_file, monkeypatch, argv):
    monkeypatch.setenv("EXPCHECK_TOKEN", "from-the-environment")
    api = Refusing()
    call(*argv, api_factory=api)
    assert api.tokens == ["from-the-environment"]


@pytest.mark.parametrize("server", ["https://api.flagsmith.com", "https://flags.example.com", "not a url"])
@pytest.mark.parametrize("command", ["run", "inspect"])
def test_the_token_file_is_never_sent_to_a_server_that_is_not_local(token_file, command, server):
    api = Refusing()
    extra = ("--environment", "envkey") if command == "inspect" else ()
    code, out, err = call(command, "--server", server, *extra, api_factory=api)
    assert api.tokens == [] and code == 2 and "EXPCHECK_TOKEN is not set" in err


def test_an_injected_environment_never_reads_the_token_file(token_file):
    api = Refusing()
    code, out, err = call("run", api_factory=api, env={})
    assert api.tokens == [] and "EXPCHECK_TOKEN is not set" in err


def test_a_blank_environment_token_counts_as_no_token(token_file, monkeypatch):
    monkeypatch.setenv("EXPCHECK_TOKEN", "  ")
    api = Refusing()
    call("run", api_factory=api)
    assert api.tokens == [OLD]
