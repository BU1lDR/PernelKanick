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


def _call(argv: list[str]) -> Run:
    out, err = io.StringIO(), io.StringIO()
    code = main(argv, out=out, err=err)
    assert out.getvalue(), f"no report on stdout (exit {code}): {err.getvalue()}"
    return Run(code, json.loads(out.getvalue()), err.getvalue())


def run_cli(*args: str) -> Run:
    """`expcheck run <args> --json`, in this process, with the token and the server from the environment."""
    return _call(["run", *args, "--json"])


def inspect_cli(env_key: str, *args: str) -> Run:
    """`expcheck inspect --environment <key> <args> --json`, in this process, with the token and the server from the environment."""
    return _call(["inspect", "--environment", env_key, *args, "--json"])


def _api(method: str, path: str) -> requests.Response:
    resp = requests.request(method, SERVER + "/api/v1" + path, headers={"Authorization": "Token " + os.environ["EXPCHECK_TOKEN"]}, timeout=10)
    resp.raise_for_status()
    return resp


def _items(path: str) -> list[dict]:
    data = _api("GET", path).json()
    return data["results"] if isinstance(data, dict) else data


def expcheck_organisations() -> set[str]:
    """Names of the disposable organisations that exist on the server right now."""
    return {o["name"] for o in _items("/organisations/") if o["name"].startswith("expcheck_")}


def kept_environment(org_name: str) -> tuple[int, str]:
    """(organisation id, environment key) of a disposable organisation that `run --keep` left on the server."""
    org = next(o for o in _items("/organisations/") if o["name"] == org_name)
    project = _items(f"/projects/?organisation={org['id']}")[0]
    return org["id"], _items(f"/environments/?project={project['id']}")[0]["api_key"]


def delete_organisation(org_id: int) -> None:
    _api("DELETE", f"/organisations/{org_id}/")
