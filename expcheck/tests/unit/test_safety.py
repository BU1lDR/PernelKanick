import pytest

from expcheck.safety import (
    LOCAL_HOSTS,
    PREFIX,
    SafetyError,
    check_write_target,
    is_cloud_host,
    redact,
    require_prefix,
)


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8000",
        "http://127.0.0.1:8000/api/v1/",
        "http://[::1]:8000",
        "http://host.docker.internal:8000",
        "http://LOCALHOST:8000",
    ],
)
def test_local_hosts_allowed(url):
    assert check_write_target(url) is None


def test_constants():
    assert PREFIX == "expcheck_"
    assert LOCAL_HOSTS == ("localhost", "127.0.0.1", "::1", "host.docker.internal")


def test_remote_refused_names_the_host():
    with pytest.raises(SafetyError) as err:
        check_write_target("https://flags.example.com")
    assert "flags.example.com" in str(err.value)
    assert "--allow-remote" in str(err.value)


def test_allow_remote_needs_the_exact_host():
    assert check_write_target("https://flags.example.com", ["flags.example.com"]) is None
    for allowed in (["example.com"], ["*.example.com"], ["flags.example.com.evil.net"]):
        with pytest.raises(SafetyError):
            check_write_target("https://flags.example.com", allowed)


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost@evil.example/",
        "http://localhost.evil.example",
        "http://127.0.0.1.evil.example",
    ],
)
def test_userinfo_and_lookalikes_refused(url):
    with pytest.raises(SafetyError):
        check_write_target(url)


@pytest.mark.parametrize(
    "host",
    ["api.flagsmith.com", "edge.api.flagsmith.com", "flagsmith.com"],
)
def test_cloud_hosts_refused_even_when_allowed(host):
    with pytest.raises(SafetyError) as err:
        check_write_target(f"https://{host}", [host])
    assert "Cloud" in str(err.value)


def test_cloud_lookalike_is_not_cloud():
    assert check_write_target("https://notflagsmith.com", ["notflagsmith.com"]) is None


@pytest.mark.parametrize(
    ("url", "cloud"),
    [
        ("https://api.flagsmith.com", True),
        ("https://flagsmith.com/", True),
        ("https://EDGE.api.Flagsmith.com.", True),
        ("https://notflagsmith.com", False),
        ("https://flagsmith.com.evil.example", False),
        ("http://localhost:8000", False),
    ],
)
def test_is_cloud_host(url, cloud):
    assert is_cloud_host(url) is cloud


def test_is_cloud_host_needs_a_real_url():
    with pytest.raises(SafetyError):
        is_cloud_host("localhost:8000")


@pytest.mark.parametrize("url", ["ftp://localhost", "localhost:8000", "", "http://"])
def test_scheme_must_be_http_or_https(url):
    with pytest.raises(SafetyError):
        check_write_target(url)


def test_require_prefix():
    assert require_prefix("expcheck_ab12_flag") == "expcheck_ab12_flag"
    for bad in ("toggle-war", "", "expcheck_", None):
        with pytest.raises(SafetyError):
            require_prefix(bad)


def test_redact_replaces_every_secret():
    assert redact("Api-Key abc123 failed for abc123", ["abc123"]) == "Api-Key *** failed for ***"


def test_redact_ignores_empty_and_none():
    assert redact("text", ["", None]) == "text"


def test_redact_longest_first():
    assert redact("abcdef", ["abc", "abcdef"]) == "***"
