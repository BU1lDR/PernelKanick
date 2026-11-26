"""Calling expcheck against a real Flagsmith from a test. Nothing here is mocked."""

from __future__ import annotations

import io
import json
import os
from typing import NamedTuple

import requests

from expcheck.cli import main

SERVER = os.environ.get("EXPCHECK_SERVER", "http://localhost:8000").rstrip("/")
COMPOSE_FILE = os.environ.get("EXPCHECK_COMPOSE_FILE", "")


class Run(NamedTuple):
    code: int
    report: dict
    err: str


def run_cli(*args: str) -> Run:
    """`expcheck run <args> --json`, in this process, with the token and the server from the environment."""
    out, err = io.StringIO(), io.StringIO()
    code = main(["run", *args, "--json"], out=out, err=err)
    assert out.getvalue(), f"no report on stdout (exit {code}): {err.getvalue()}"
    return Run(code, json.loads(out.getvalue()), err.getvalue())


def expcheck_organisations() -> set[str]:
    """Names of the disposable organisations that exist on the server right now."""
    resp = requests.get(SERVER + "/api/v1/organisations/", headers={"Authorization": "Token " + os.environ["EXPCHECK_TOKEN"]}, timeout=10)
    resp.raise_for_status()
    data = resp.json()
    return {o["name"] for o in (data["results"] if isinstance(data, dict) else data) if o["name"].startswith("expcheck_")}
