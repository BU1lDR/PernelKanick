"""Guards: where expcheck may write, what it may delete, and secret redaction."""

from __future__ import annotations

from typing import Iterable, Sequence
from urllib.parse import urlsplit

PREFIX = "expcheck_"
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1", "host.docker.internal")
CLOUD_DOMAIN = "flagsmith.com"


class SafetyError(Exception):
    """A guard refused the action. Nothing was sent."""


def _host(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").rstrip(".")
    if parts.scheme not in ("http", "https") or not host:
        raise SafetyError("server must be an http:// or https:// URL with a host")
    return host.lower()


def _cloud(host: str) -> bool:
    return host == CLOUD_DOMAIN or host.endswith("." + CLOUD_DOMAIN)


def is_cloud_host(url: str) -> bool:
    """True when `url` points at Flagsmith Cloud (flagsmith.com or a subdomain of it)."""
    return _cloud(_host(url))


def is_local_host(url: str) -> bool:
    """True when `url` points at this machine. Raises SafetyError for a URL that is no http(s) address."""
    return _host(url) in LOCAL_HOSTS


def check_write_target(url: str, allow_remote: Sequence[str] = ()) -> None:
    """Raise SafetyError unless `url` may receive writes.

    Local hosts always pass. Any other host passes only when named exactly in
    `allow_remote`. Flagsmith Cloud (flagsmith.com and its subdomains) never passes.
    """
    host = _host(url)
    if _cloud(host):
        raise SafetyError(f"refusing to write to {host}: it is Flagsmith Cloud, expcheck never writes there")
    if host in LOCAL_HOSTS or host in {h.lower() for h in allow_remote}:
        return
    raise SafetyError(
        f"refusing to write to {host}: only {', '.join(LOCAL_HOSTS)} are allowed; "
        f"to allow exactly this host pass --allow-remote {host}"
    )


def require_prefix(name: str) -> str:
    """Return `name` if it is an expcheck-created object name, else raise SafetyError."""
    if not isinstance(name, str) or not name.startswith(PREFIX) or len(name) == len(PREFIX):
        raise SafetyError(f"refusing to touch {name!r}: expcheck only deletes objects named {PREFIX}*")
    return name


def redact(text: str, secrets: Iterable[str | None]) -> str:
    """Replace every secret in `text` with ***, longest secret first."""
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        text = text.replace(secret, "***")
    return text
