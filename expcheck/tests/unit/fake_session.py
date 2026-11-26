"""A stand-in for requests.Session that serves the recorded fixtures and logs every call."""

from __future__ import annotations

import json
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
ENV_KEY = "envkey0123456789abcdefg"  # fixtures hold the placeholder <ENV_KEY>
VERSION = "2.295.2"


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


class Call(NamedTuple):
    method: str
    url: str
    json: object
    headers: dict


class FakeResponse:
    def __init__(self, status: int, body=None, text: str | None = None, headers: dict | None = None):
        self.status_code = status
        self._body = body
        self.text = text if text is not None else ("" if body is None else json.dumps(body))
        self.headers = dict(headers or {})

    def json(self):
        if self._body is None:
            raise ValueError("no JSON body")
        return self._body


class FakeSession:
    """Unknown routes answer 404. Every response carries the Flagsmith-Version header unless version=None."""

    def __init__(self, *fixtures: str, version: str | None = VERSION):
        self.calls: list[Call] = []
        self.version = version
        self._routes: dict[tuple[str, str], tuple[int, object, str | None]] = {}
        self._raise: Exception | None = None
        for name in fixtures:
            self.use(name)

    def use(self, name: str) -> None:
        fx = fixture(name)
        body, text = fx["response"], None
        if isinstance(body, dict) and "_non_json" in body:
            body, text = None, body["_non_json"]
        self.respond(fx["request"]["method"], fx["request"]["path"], fx["status"], body, text)

    def respond(self, method: str, path: str, status: int, body=None, text: str | None = None) -> None:
        self._routes[(method, path.replace(ENV_KEY, "<ENV_KEY>"))] = (status, body, text)

    def fail_with(self, exc: Exception) -> None:
        self._raise = exc

    def request(self, method, url, headers=None, json=None, timeout=None, **_):
        self.calls.append(Call(method, url, json, dict(headers or {})))
        if self._raise is not None:
            raise self._raise
        path = urlsplit(url).path.replace(ENV_KEY, "<ENV_KEY>")
        status, body, text = self._routes.get((method, path), (404, {"detail": "Not found."}, None))
        return FakeResponse(status, body, text, {"Flagsmith-Version": self.version} if self.version else {})
