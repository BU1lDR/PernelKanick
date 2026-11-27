"""The only module that knows Flagsmith's REST routes and payload shapes.

Every route and field below was recorded against a real instance (fixtures/, docs/SPIKE.md).
When the platform moves one, the failure is an AdapterMismatch naming the masked route,
never a traceback and never a silent wrong answer.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Mapping, Sequence

import requests

from expcheck.safety import SafetyError, check_write_target, redact, require_prefix
from expcheck.stats import Inference, VariantStats

CONTROL = "control"
HYPOTHESIS = "expcheck synthetic traffic"
VERSION_HEADER = "Flagsmith-Version"
TESTED_SERVER_VERSION = "2.295.2"  # the release every recorded response in fixtures/ came from


class AdapterMismatch(Exception):
    """A response did not look like the recorded ones. `route` is masked: no host, no environment key."""

    def __init__(self, route: str, status: int | None = None, detail: str = "") -> None:
        self.route, self.status, self.detail = route, status, detail
        shown = "no response" if status is None else f"HTTP {status}"
        super().__init__(f"{route} ({shown})" + (f": {detail}" if detail else ""))


@dataclass(frozen=True)
class Organisation:
    id: int
    name: str


@dataclass(frozen=True)
class Project:
    id: int
    name: str
    organisation_id: int


@dataclass(frozen=True)
class Environment:
    id: int
    name: str
    api_key: str = field(repr=False)


@dataclass(frozen=True)
class Option:
    id: int
    key: str | None
    value: str


@dataclass(frozen=True)
class Feature:
    id: int
    name: str
    options: tuple[Option, ...]


@dataclass(frozen=True)
class Metric:
    id: int
    name: str
    event: str


@dataclass(frozen=True)
class Experiment:
    id: int
    name: str
    status: str
    feature_id: int
    started_at: datetime | None
    metric_ids: tuple[int, ...] = ()
    shares: dict[str, float] = field(default_factory=dict)  # variant key -> percent, control included; {} if unreadable
    options: tuple[Option, ...] = ()  # the flag's multivariate options as the read embeds them; () in the create answer


@dataclass(frozen=True)
class WarehouseConnection:
    id: int
    kind: str
    status: str
    source: str | None


@dataclass(frozen=True)
class WarehouseEvents:
    total: int
    names: tuple[str, ...]


@dataclass(frozen=True)
class ExperimentResults:
    as_of: datetime | None
    refresh_requested_at: datetime | None
    last_error_at: datetime | None
    is_final: bool
    variants: dict[str, VariantStats]
    srm_p_value: float | None
    inference: Inference | None


@dataclass(frozen=True)
class ExperimentExposures:
    as_of: datetime | None
    refresh_requested_at: datetime | None
    last_error_at: datetime | None
    is_final: bool
    excluded_identities: int | None
    new_identities: dict[str, int]


def _dt(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value.replace("Z", "+00:00"))  # 3.10 rejects "Z"


def _items(body: Any) -> list:
    # ponytail: first page only; list endpoints are paginated but a disposable run has a handful of rows
    return body["results"] if isinstance(body, dict) else body


def _organisation(o: dict) -> Organisation:
    return Organisation(o["id"], o["name"])


def _project(p: dict) -> Project:
    return Project(p["id"], p["name"], p["organisation"])


def _environment(e: dict) -> Environment:
    return Environment(e["id"], e["name"], e["api_key"])


def _option(o: dict) -> Option:
    value = next((o[k] for k in ("string_value", "integer_value", "boolean_value") if o.get(k) is not None), "")
    return Option(o["id"], o.get("key"), str(value))


def _feature(f: dict) -> Feature:
    return Feature(f["id"], f["name"], tuple(_option(o) for o in f.get("multivariate_options") or ()))


def _metric(m: dict) -> Metric:
    return Metric(m["id"], m["name"], m["definition"]["event"])


def _connection(c: dict) -> WarehouseConnection:
    return WarehouseConnection(c["id"], c["warehouse_type"], c["status"], (c.get("config") or {}).get("source"))


def _shares(e: dict) -> dict[str, float]:
    rollout, feature = e.get("experiment_rollout"), e["feature"]
    if not rollout or not isinstance(feature, dict):
        return {}
    keys = {o["id"]: o.get("key") for o in feature.get("multivariate_options") or ()}
    shares: dict[str, float] = {}
    for v in rollout.get("multivariate_feature_state_values") or ():
        key = keys.get(v["multivariate_feature_option"])
        if key:  # an option without a key is not counted by the platform
            shares[key] = float(v["percentage_allocation"])
    shares[CONTROL] = max(0.0, 100.0 - sum(shares.values()))
    return shares


def _experiment(e: dict) -> Experiment:
    feature = e["feature"]  # a dict in reads, a bare id in the create response
    return Experiment(
        e["id"],
        e["name"],
        e["status"],
        feature["id"] if isinstance(feature, dict) else feature,
        _dt(e.get("started_at")),
        tuple(m["metric"] for m in e.get("metrics") or ()),
        _shares(e),
        tuple(_option(o) for o in feature.get("multivariate_options") or ()) if isinstance(feature, dict) else (),
    )


def _results(body: dict) -> ExperimentResults | None:
    r = body["results"]
    if r is None:
        return None
    payload = r["payload"] or {}
    metrics = payload.get("metrics") or []
    metric = metrics[0] if metrics else {}
    variants = {k: VariantStats(v["n"], v["sum"], v["sum_squares"]) for k, v in (metric.get("variants") or {}).items()}
    inference = None
    # ponytail: two arms only; with several treatments the first keyed entry that has numbers wins
    for key, inf in sorted((metric.get("inference") or {}).items()):
        if key != CONTROL and inf:
            inference = Inference(inf["lift"], inf["ci_low"], inf["ci_high"], inf["chance_to_win"])
            break
    return ExperimentResults(
        _dt(r["as_of"]), _dt(r.get("refresh_requested_at")), _dt(r.get("last_error_at")), bool(r["is_final"]), variants, payload.get("srm_p_value"), inference
    )


def _exposures(body: dict) -> ExperimentExposures | None:
    e = body["exposures"]
    if e is None:
        return None
    payload = e["payload"] or {}
    new: dict[str, int] = {}
    for point in (payload.get("timeseries") or {}).get("points") or ():
        for variant, n in point["new_identities"].items():
            new[variant] = new.get(variant, 0) + n
    return ExperimentExposures(
        _dt(e["as_of"]), _dt(e.get("refresh_requested_at")), _dt(e.get("last_error_at")), bool(e["is_final"]), payload.get("excluded_identities"), new
    )


def _mask(path: str) -> str:
    return re.sub(r"(/environments/)[^/]+", r"\1<env>", path)


def _root(url: str) -> str:
    """The instance's address without a trailing slash or the /api/v1 path someone copied along."""
    base = url.rstrip("/")
    return base[: -len("/api/v1")] if base.endswith("/api/v1") else base


class FlagsmithApi:
    """Thin client. Writes pass the target guard first; a read-only client refuses them all."""

    def __init__(
        self,
        base_url: str,
        token: str,
        session: requests.Session | None = None,
        read_only: bool = False,
        allow_remote: Sequence[str] = (),
        scheme: str = "Token",
        timeout: float = 30.0,
    ) -> None:
        self._base = _root(base_url)
        self._token = token
        self._session = session or requests.Session()
        self._read_only = read_only
        self._allow_remote = tuple(allow_remote)
        self._headers = {"Authorization": f"{scheme} {token}", "Accept": "application/json"}
        self._timeout = timeout
        self._version: str | None = None
        self.calls = 0

    # -- plumbing ---------------------------------------------------------------------------

    def _guard(self) -> None:
        if self._read_only:
            raise SafetyError("this client is read-only: refusing to write")
        check_write_target(self._base, self._allow_remote)

    def _fail(self, path: str, status: int | None, detail: str) -> AdapterMismatch:
        secrets = [self._token, *re.findall(r"/environments/([^/]+)", path)]
        return AdapterMismatch(_mask(path), status, redact(detail, secrets)[:200])  # redact first: truncating could cut a secret in half

    def _request(
        self,
        method: str,
        path: str,
        json: Any = None,
        ok: Sequence[int] | None = (200,),
        write: bool = False,
        parse: bool = True,
    ) -> tuple[int, Any]:
        if write or method != "GET":  # the method decides too, so a caller that forgets write=True is still guarded
            self._guard()
        self.calls += 1
        try:
            resp = self._session.request(method, self._base + path, headers=self._headers, json=json, timeout=self._timeout)
        except requests.RequestException as exc:  # its text embeds the full URL, key included: keep the class name only
            raise self._fail(path, None, type(exc).__name__) from None
        self._version = resp.headers.get(VERSION_HEADER) or self._version
        status = resp.status_code
        if ok is not None and status not in ok:
            raise self._fail(path, status, resp.text)
        if not parse:
            return status, None
        try:
            return status, resp.json()
        except ValueError:
            raise self._fail(path, status, "response is not JSON") from None

    def _map(self, path: str, status: int, build: Callable[[Any], Any], body: Any) -> Any:
        try:
            return build(body)
        except (KeyError, TypeError, ValueError, AttributeError, IndexError) as exc:
            raise self._fail(path, status, f"unexpected response shape: {type(exc).__name__} {exc}") from None

    def _get(self, path: str, build: Callable[[Any], Any]) -> Any:
        status, body = self._request("GET", path)
        return self._map(path, status, build, body)

    def _post(self, path: str, build: Callable[[Any], Any], json: Any = None, ok: Sequence[int] = (201,)) -> Any:
        status, body = self._request("POST", path, json, ok, write=True)
        return self._map(path, status, build, body)

    @staticmethod
    def _env(env_key: str, tail: str) -> str:
        return f"/api/v1/environments/{env_key}/{tail}"

    # -- reads ------------------------------------------------------------------------------

    def probe(self) -> tuple[int | None, str | None, str | None]:
        """(HTTP status, transport error class name, server version) of GET organisations. Never raises."""
        try:
            status, _ = self._request("GET", "/api/v1/organisations/", ok=None, parse=False)
        except AdapterMismatch as exc:
            return None, exc.detail, None
        return status, None, self._version

    def server_version(self) -> str | None:
        """From the Flagsmith-Version response header; there is no version endpoint."""
        return self._version or self.probe()[2]

    def list_organisations(self) -> list[Organisation]:
        return self._get("/api/v1/organisations/", lambda b: [_organisation(o) for o in _items(b)])

    def get_experiment(self, env_key: str, experiment_id: int) -> Experiment:
        return self._get(self._env(env_key, f"experiments/{experiment_id}/"), _experiment)

    def list_experiments(self, env_key: str) -> list[Experiment]:
        return self._get(self._env(env_key, "experiments/"), lambda b: [_experiment(e) for e in _items(b)])

    def get_feature(self, project_id: int, feature_id: int) -> Feature:
        return self._get(f"/api/v1/projects/{project_id}/features/{feature_id}/", _feature)

    def list_metrics(self, env_key: str) -> list[Metric]:
        return self._get(self._env(env_key, "experiment-metrics/"), lambda b: [_metric(m) for m in _items(b)])

    def list_warehouse_connections(self, env_key: str) -> list[WarehouseConnection]:
        return self._get(self._env(env_key, "warehouse-connections/"), lambda b: [_connection(c) for c in _items(b)])

    def get_warehouse_events(self, env_key: str, include_names: bool = True) -> WarehouseEvents | None:
        """Event counters of the environment's warehouse connection; None when it has none."""
        path = self._env(env_key, "warehouse-connections/")
        status, body = self._request("GET", path)
        found = self._map(path, status, lambda b: (_items(b)[0]["id"], int(_items(b)[0].get("total_events_received") or 0)) if _items(b) else None, body)
        if found is None:
            return None
        connection_id, total = found
        names: tuple[str, ...] = ()
        if include_names:
            names = self._get(f"{path}{connection_id}/events/", lambda b: tuple(b["events"]))
        return WarehouseEvents(total, names)

    def get_results(self, env_key: str, experiment_id: int) -> ExperimentResults | None:
        return self._get(self._env(env_key, f"experiments/{experiment_id}/results/"), _results)

    def get_exposures(self, env_key: str, experiment_id: int) -> ExperimentExposures | None:
        return self._get(self._env(env_key, f"experiments/{experiment_id}/exposures/"), _exposures)

    # -- writes -----------------------------------------------------------------------------

    def create_organisation(self, name: str) -> Organisation:
        return self._post("/api/v1/organisations/", _organisation, {"name": name})

    def create_project(self, organisation_id: int, name: str) -> Project:
        return self._post("/api/v1/projects/", _project, {"name": name, "organisation": organisation_id})

    def create_environment(self, project_id: int, name: str) -> Environment:
        return self._post("/api/v1/environments/", _environment, {"name": name, "project": project_id})

    def create_warehouse_connection(self, env_key: str) -> WarehouseConnection:
        body = {"warehouse_type": "postgres", "config": {"source": "flagsmith_database"}}
        return self._post(self._env(env_key, "warehouse-connections/"), _connection, body)

    def test_warehouse_connection(self, env_key: str, connection_id: int) -> WarehouseConnection:
        path = self._env(env_key, f"warehouse-connections/{connection_id}/test-warehouse-connection/")
        return self._post(path, _connection, {}, ok=(200,))

    def create_feature(self, project_id: int, name: str) -> Feature:
        body = {"name": name, "default_enabled": True, "initial_value": CONTROL, "type": "MULTIVARIATE"}
        return self._post(f"/api/v1/projects/{project_id}/features/", _feature, body)

    def add_option(self, project_id: int, feature_id: int, key: str | None, value: str) -> Option:
        body: dict[str, Any] = {"type": "unicode", "string_value": value, "default_percentage_allocation": 0, "feature": feature_id}
        if key is not None:
            body["key"] = key
        return self._post(f"/api/v1/projects/{project_id}/features/{feature_id}/mv-options/", _option, body)

    def create_metric(self, env_key: str, name: str, event: str) -> Metric:
        body = {"name": name, "aggregation": "occurrence", "direction": "up", "definition": {"version": 1, "event": event}}
        return self._post(self._env(env_key, "experiment-metrics/"), _metric, body)

    def create_experiment(self, env_key: str, name: str, feature_id: int, metric_id: int, option_allocations: Mapping[int, int]) -> Experiment:
        body = {
            "feature": feature_id,
            "name": name,
            "hypothesis": HYPOTHESIS,
            "metrics": [{"metric": metric_id, "expected_direction": "increase"}],
            "experiment_rollout": {
                "enabled": True,
                "rollout_percentage": 100,
                "feature_state_value": {"type": "string", "value": CONTROL},
                "multivariate_feature_state_values": [
                    {"multivariate_feature_option": option_id, "percentage_allocation": pct} for option_id, pct in option_allocations.items()
                ],
            },
        }
        return self._post(self._env(env_key, "experiments/"), _experiment, body)

    def start_experiment(self, env_key: str, experiment_id: int) -> Experiment:
        return self._post(self._env(env_key, f"experiments/{experiment_id}/start/"), _experiment, ok=(200,))

    def complete_experiment(self, env_key: str, experiment_id: int) -> Experiment:
        # 2.295.x answers 400 without a rollout decision; older versions ignore the body
        return self._post(self._env(env_key, f"experiments/{experiment_id}/complete/"), _experiment, {"rollout_decision": CONTROL}, ok=(200,))

    def refresh_results(self, env_key: str, experiment_id: int) -> int:
        """HTTP status: 202 accepted, 400 not running or final, 429 asked again within 5 minutes."""
        path = self._env(env_key, f"experiments/{experiment_id}/results/refresh/")
        return self._request("POST", path, ok=(202, 400, 429), write=True, parse=False)[0]

    def refresh_exposures(self, env_key: str, experiment_id: int) -> int:
        path = self._env(env_key, f"experiments/{experiment_id}/exposures/refresh/")
        return self._request("POST", path, ok=(202, 400, 429), write=True, parse=False)[0]

    def delete_organisation(self, org: Organisation) -> None:
        """Hides the organisation and everything in it. Only `expcheck_` names are accepted."""
        require_prefix(org.name)
        self._request("DELETE", f"/api/v1/organisations/{org.id}/", ok=(204,), write=True, parse=False)


REGISTER_PATH = "/api/v1/auth/users/"


@dataclass(frozen=True)
class Registration:
    """A throwaway user: its API token, and the login that opens the same account in the dashboard. Neither secret shows in a repr."""

    token: str = field(repr=False)
    email: str
    password: str = field(repr=False)


def register_user(base_url: str, allow_remote: Sequence[str] = (), session: requests.Session | None = None, timeout: float = 30.0) -> Registration:
    """Register a throwaway user on an instance that allows self-registration (the stock stack does).

    The password is random and local to this call; it comes back with the token so that `bootstrap` can save the dashboard login too.
    No Authorization header goes out, because a header without valid credentials is answered 401 before the route is looked at.
    """
    base = _root(base_url)
    check_write_target(base, allow_remote)
    tag, password = secrets.token_hex(5), f"Pw-{secrets.token_hex(16)}-Aa1!"
    body = {"email": f"expcheck_{tag}@example.com", "first_name": "expcheck", "last_name": tag, "password": password, "re_password": password}
    try:
        resp = (session or requests.Session()).request("POST", base + REGISTER_PATH, json=body, timeout=timeout)
    except requests.RequestException as exc:  # its text embeds the full URL: keep the class name only
        raise AdapterMismatch(REGISTER_PATH, None, type(exc).__name__) from None
    if resp.status_code != 201:
        raise AdapterMismatch(REGISTER_PATH, resp.status_code, redact(resp.text, [password])[:200])
    try:
        return Registration(resp.json()["key"], body["email"], password)  # the registration answer carries the user's token, so no login call follows
    except (ValueError, KeyError, TypeError):
        raise AdapterMismatch(REGISTER_PATH, resp.status_code, "the answer has no token") from None
