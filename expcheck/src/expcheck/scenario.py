"""One disposable end-to-end run: build an experiment, push known traffic through the real SDK,
read back what the platform counted.

`run_scenario` only records facts in an `Observation`; diagnose.py decides what they mean.
Everything it creates is named `expcheck_<run id>*` and lives in one disposable organisation,
which is deleted at the end (unless `keep`), whatever happens in between.
"""

from __future__ import annotations

import importlib.metadata
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Protocol

import flagsmith
import requests
from flagsmith.analytics import EventProcessorConfig

from expcheck.api import (
    CONTROL,
    AdapterMismatch,
    FlagsmithApi,
    Metric,
    Option,
    Organisation,
    WarehouseConnection,
    WarehouseEvents,
    ExperimentExposures,
    ExperimentResults,
)
from expcheck.ledger import CANARY_EVENTS, Ledger, build_ledger
from expcheck.safety import check_write_target, redact

EVENT = "calc_done"
CANARY_EVENT = "expcheck_canary"
OPTION = "treatment"  # option key and value; the control arm is always keyed "control"
MISMATCH_WAIT_S = 65  # the platform caches warehouse event counters for 60 s
THROTTLE_WAIT_S = 330  # a results refresh is throttled to once per 5 minutes
POLL_INTERVAL_S = 1.0


@dataclass(frozen=True)
class ScenarioConfig:
    server: str
    events_url: str
    token: str = field(repr=False)
    n: int = 400
    control_rate: float = 0.20
    treatment_rate: float = 0.35
    inject: tuple[str, ...] = ()
    compose_file: str | None = None
    allow_remote: tuple[str, ...] = ()
    keep: bool = False
    compute_timeout_s: float = 90.0


@dataclass(frozen=True)
class EvalResult:
    arm: str | None  # set only when the SDK would have recorded an exposure
    in_experiment: bool
    error: str | None = None
    http_status: int | None = None


@dataclass(frozen=True)
class CanaryResult:
    status: int | None
    accepted: int | None
    rejected: tuple[str, ...] = ()  # the server's own texts
    error: str | None = None  # exception class name when nothing came back


@dataclass
class Observation:
    server_version: str | None = None
    instance_status: int | None = None
    instance_error: str | None = None
    connection: WarehouseConnection | None = None
    options: tuple[Option, ...] = ()
    metric: Metric | None = None
    experiment_status: str | None = None
    evaluations: dict[str, EvalResult] = field(default_factory=dict)
    exposures_sent: int = 0
    conversions_sent: int = 0
    canary: CanaryResult | None = None
    events: WarehouseEvents | None = None
    events_retry: WarehouseEvents | None = None
    results_refresh_status: int | None = None
    exposures_refresh_status: int | None = None
    results: ExperimentResults | None = None
    exposures: ExperimentExposures | None = None
    compute_seconds: float | None = None
    project_name: str | None = None
    cleaned_up: bool = False
    cleanup_error: str | None = None
    fatal_error: str | None = None
    adapter_mismatch: AdapterMismatch | None = None  # set when fatal_error came from the REST adapter
    rest_calls: int = 0
    elapsed_s: float = 0.0


class SdkLike(Protocol):
    def get_experiment_flag(self, feature_name: str, identifier: str): ...
    def track_event(self, event: str, identifier: str | None = None, **kw) -> None: ...
    def flush_events(self) -> None: ...
    def close(self) -> None: ...


SdkFactory = Callable[[str, str, str], SdkLike]  # (environment_key, api_url, events_url)


def default_sdk_factory(environment_key: str, api_url: str, events_url: str) -> SdkLike:
    return flagsmith.Flagsmith(
        environment_key=environment_key,
        api_url=api_url,
        enable_events=True,
        event_processor_config=EventProcessorConfig(events_api_url=events_url),
    )


def new_run_id() -> str:
    return uuid.uuid4().hex[:8]


def expected_events(ledger: Ledger, canary: CanaryResult | None) -> int:
    """What the warehouse should hold: exposures plus conversions, plus the canary if the server took it."""
    return ledger.expected_event_total() + (CANARY_EVENTS if canary is not None and canary.accepted else 0)


def send_canary(events_url: str, env_key: str, run_id: str, session=None, timeout: float = 10.0) -> CanaryResult:
    """POST one valid, uniquely named event straight to the ingest route and read the reply.

    The SDK never reads that reply, so this is the only place a rejection becomes visible. Never raises.
    """
    try:
        version = importlib.metadata.version("flagsmith")
    except importlib.metadata.PackageNotFoundError:
        version = "unknown"
    event = {
        "event": CANARY_EVENT,
        "feature_name": None,
        "identifier": f"expcheck_{run_id}_canary",
        "value": None,
        "traits": None,
        "metadata": {"sdk_version": version},
        "timestamp": int(time.time() * 1000),
    }
    headers = {
        "X-Environment-Key": env_key,
        "Flagsmith-SDK-User-Agent": f"flagsmith-python-sdk/{version}",
        "Content-Type": "application/json; charset=utf-8",
    }
    try:
        resp = (session or requests).request("POST", events_url.rstrip("/") + "/v1/events", headers=headers, json={"events": [event]}, timeout=timeout)
    except requests.RequestException as exc:  # its text embeds the URL: keep the class name only
        return CanaryResult(None, None, (), type(exc).__name__)
    try:
        data = resp.json()
    except ValueError:
        data = None
    data = data if isinstance(data, dict) else {}
    accepted = data.get("accepted")
    accepted = accepted if isinstance(accepted, int) and not isinstance(accepted, bool) else None
    listed = data.get("rejected")
    texts: list[str] = []
    if isinstance(listed, list) and listed:
        texts = [str(r.get("error", r)) if isinstance(r, dict) else str(r) for r in listed]
    elif resp.status_code >= 400:
        texts = [str(data.get("detail") or resp.text or f"HTTP {resp.status_code}")]
    return CanaryResult(resp.status_code, accepted, tuple(redact(t, [env_key])[:200] for t in texts), None)


def _http_status(exc: BaseException) -> int | None:
    """The HTTP status behind an SDK error: the SDK wraps a requests.HTTPError in FlagsmithAPIError."""
    for err in (exc, exc.__cause__):
        status = getattr(getattr(err, "response", None), "status_code", None)
        if isinstance(status, int):
            return status
    return None


def advanced(c) -> bool:
    """The computation finished after the refresh was requested."""
    return c is not None and c.as_of is not None and (c.refresh_requested_at is None or c.as_of >= c.refresh_requested_at)


def settled(c) -> bool:
    return c is not None and (c.last_error_at is not None or advanced(c))


class _Run:
    def __init__(self, api: FlagsmithApi, cfg: ScenarioConfig, sdk_factory: SdkFactory, sleep, clock, canary) -> None:
        self.api, self.cfg, self.sdk_factory, self.sleep, self.clock, self.canary = api, cfg, sdk_factory, sleep, clock, canary
        self.obs = Observation()
        self.run_id = new_run_id()
        self.name = f"expcheck_{self.run_id}"
        self.secrets: list[str] = [cfg.token]
        self.org: Organisation | None = None
        self.env_key = ""
        self.feature_name = ""
        self.experiment_id = 0
        self.ledger: Ledger | None = None

    def go(self) -> tuple[Ledger | None, Observation]:
        started = self.clock()
        try:
            self._execute()
        except Exception as exc:
            self.obs.fatal_error = self._describe(exc)
            if isinstance(exc, AdapterMismatch):
                self.obs.adapter_mismatch = exc
        finally:  # also runs when Ctrl-C ends the run
            self._cleanup()
            self.obs.rest_calls = self.api.calls
            self.obs.elapsed_s = self.clock() - started
        return self.ledger, self.obs

    def _describe(self, exc: BaseException) -> str:
        return f"{type(exc).__name__}: {redact(str(exc), self.secrets)}"[:300]

    def _execute(self) -> None:
        obs = self.obs
        obs.instance_status, obs.instance_error, obs.server_version = self.api.probe()
        if obs.instance_status is None or not 200 <= obs.instance_status < 300:
            return
        if not self._setup():
            return
        self._send()
        if self.ledger is None:
            return
        self._read_events()
        self._compute()

    def _setup(self) -> bool:
        """Create the experiment and read back what the platform made of it. True when traffic may be sent."""
        api, obs, name = self.api, self.obs, self.name
        self.org = api.create_organisation(name)
        obs.project_name = name
        project = api.create_project(self.org.id, name)
        env = api.create_environment(project.id, name)
        self.env_key = env.api_key
        self.secrets.append(env.api_key)
        conn = api.create_warehouse_connection(env.api_key)
        if conn.status != "connected":
            conn = api.test_warehouse_connection(env.api_key, conn.id)
        obs.connection = conn
        feature = api.create_feature(project.id, f"{name}_flag")
        self.feature_name = feature.name
        option = api.add_option(project.id, feature.id, OPTION, OPTION)
        metric = api.create_metric(env.api_key, f"{name}_metric", EVENT)
        experiment = api.create_experiment(env.api_key, f"{name}_exp", feature.id, metric.id, {option.id: 50})
        self.experiment_id = experiment.id
        api.start_experiment(env.api_key, experiment.id)
        obs.options = api.get_feature(project.id, feature.id).options
        obs.metric = next((m for m in api.list_metrics(env.api_key) if m.id == metric.id), None)
        obs.experiment_status = api.get_experiment(env.api_key, experiment.id).status
        return obs.experiment_status == "running" and conn.status == "connected"

    def _evaluate(self, sdk: SdkLike, identifier: str) -> EvalResult:
        try:
            flag = sdk.get_experiment_flag(self.feature_name, identifier)
        except Exception as exc:
            return EvalResult(None, False, self._describe(exc), _http_status(exc))
        meta = getattr(flag, "experiment", None)
        in_experiment = bool(meta and meta.in_experiment)
        variant = getattr(flag, "variant", None)
        # the SDK records an exposure only for an enabled flag, inside the experiment, with a keyed variant
        exposed = in_experiment and bool(getattr(flag, "enabled", False)) and variant is not None
        return EvalResult(variant if exposed else None, in_experiment)

    def _send(self) -> None:
        obs, cfg = self.obs, self.cfg
        sdk = self.sdk_factory(self.env_key, cfg.server.rstrip("/") + "/api/v1/", cfg.events_url)
        try:
            arms: dict[str, str] = {}
            for index in range(cfg.n):
                identifier = f"{self.name}_{index:04d}"
                result = obs.evaluations[identifier] = self._evaluate(sdk, identifier)
                if result.arm is not None:
                    arms[identifier] = result.arm
            if not arms:
                return
            self.ledger = build_ledger(arms, {CONTROL: cfg.control_rate, OPTION: cfg.treatment_rate}, EVENT)
            obs.exposures_sent = len(self.ledger.records)
            converters = self.ledger.identifiers_to_convert()
            for identifier in converters:
                sdk.track_event(EVENT, identifier=identifier)
            obs.conversions_sent = len(converters)
            obs.canary = self.canary(cfg.events_url, self.env_key, self.run_id)
            sdk.flush_events()
        finally:
            try:
                sdk.close()
            except Exception:
                pass  # nothing left to lose: the cleanup below must still run

    def _read_events(self) -> None:
        obs, api = self.obs, self.api
        obs.events = api.get_warehouse_events(self.env_key)
        if obs.events is None or obs.events.total != expected_events(self.ledger, obs.canary):
            self.sleep(MISMATCH_WAIT_S)
            obs.events_retry = api.get_warehouse_events(self.env_key, include_names=False)

    def _compute(self) -> None:
        obs, api, key, exp_id = self.obs, self.api, self.env_key, self.experiment_id
        obs.results_refresh_status = api.refresh_results(key, exp_id)
        obs.exposures_refresh_status = api.refresh_exposures(key, exp_id)
        if 429 in (obs.results_refresh_status, obs.exposures_refresh_status):
            self.sleep(THROTTLE_WAIT_S)
            if obs.results_refresh_status == 429:
                obs.results_refresh_status = api.refresh_results(key, exp_id)
            if obs.exposures_refresh_status == 429:
                obs.exposures_refresh_status = api.refresh_exposures(key, exp_id)
        want_results = obs.results_refresh_status == 202  # any other answer is recorded, not awaited
        want_exposures = obs.exposures_refresh_status == 202
        start = self.clock()
        while True:
            if want_results and not settled(obs.results):
                obs.results = api.get_results(key, exp_id)
            if want_exposures and not settled(obs.exposures):
                obs.exposures = api.get_exposures(key, exp_id)
            waiting = (want_results and not settled(obs.results)) or (want_exposures and not settled(obs.exposures))
            if not waiting or self.clock() - start >= self.cfg.compute_timeout_s:
                break
            self.sleep(POLL_INTERVAL_S)
        if advanced(obs.results) and advanced(obs.exposures):
            obs.compute_seconds = self.clock() - start

    def _cleanup(self) -> None:
        if self.cfg.keep or self.org is None:
            return
        try:
            self.api.delete_organisation(self.org)
            self.obs.cleaned_up = True
        except Exception as exc:
            self.obs.cleanup_error = self._describe(exc)


def run_scenario(
    api: FlagsmithApi,
    cfg: ScenarioConfig,
    sdk_factory: SdkFactory = default_sdk_factory,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    canary: Callable[[str, str, str], CanaryResult] = send_canary,
) -> tuple[Ledger | None, Observation]:
    """Run the scenario and return (what was sent, what was observed). Raises SafetyError before any call."""
    check_write_target(cfg.server, cfg.allow_remote)
    check_write_target(cfg.events_url, cfg.allow_remote)  # the SDK writes there too
    return _Run(api, cfg, sdk_factory, sleep, clock, canary).go()
