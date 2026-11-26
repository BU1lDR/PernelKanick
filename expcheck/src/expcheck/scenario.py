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
from expcheck.compose import TASK_PROCESSOR, ComposeControl, NotRunning
from expcheck.ledger import CANARY_EVENTS, Ledger, build_ledger
from expcheck.safety import check_write_target, redact

EVENT = "calc_done"
CANARY_EVENT = "expcheck_canary"
OPTION = "treatment"  # option key and value; the control arm is always keyed "control"
OPTION_SHARE = 50  # percent of the identities the experiment gives the option; control keeps the rest
INVALID_KEY = "expcheck_invalid_key"  # fault F3: belongs to no environment
MISMATCH_WAIT_S = 65  # the platform caches warehouse event counters for 60 s
THROTTLE_WAIT_S = 330  # a results refresh is throttled to once per 5 minutes
POLL_INTERVAL_S = 1.0
BACKDATE_MS = 300_000  # fault F6: conversions dated 5 minutes ago, before the first exposure
OLD_EVENT_MS = 11 * 24 * 3600 * 1000  # fault F10: ingest rejects events older than 10 days
INGEST_BATCH = 100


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
    restore_error: str | None = None  # fault F8: the task processor did not start again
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


def _sdk_version() -> str:
    try:
        return importlib.metadata.version("flagsmith")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _event(name: str, identifier: str, timestamp_ms: int) -> dict:
    """One event in the shape the Python SDK posts."""
    return {
        "event": name,
        "feature_name": None,
        "identifier": identifier,
        "value": None,
        "traits": None,
        "metadata": {"sdk_version": _sdk_version()},
        "timestamp": timestamp_ms,
    }


def send_canary(events_url: str, env_key: str, run_id: str, session=None, timeout: float = 10.0, invalid: bool = False) -> CanaryResult:
    """POST one valid, uniquely named event straight to the ingest route and read the reply.

    The SDK never reads that reply, so this is the only place a rejection becomes visible. Never raises.
    `invalid` (fault F10) adds two events the server must reject: one too old, one with a name over 256 characters.
    """
    now, who = int(time.time() * 1000), f"expcheck_{run_id}_canary"
    batch = [_event(CANARY_EVENT, who, now)]
    if invalid:
        batch += [_event(CANARY_EVENT, who, now - OLD_EVENT_MS), _event("x" * 300, who, now)]
    return post_events(events_url, env_key, batch, session, timeout)


def post_events(events_url: str, env_key: str, events: list[dict], session=None, timeout: float = 10.0) -> CanaryResult:
    """POST a batch straight to the ingest route and parse the reply the SDK never reads. Never raises."""
    headers = {
        "X-Environment-Key": env_key,
        "Flagsmith-SDK-User-Agent": f"flagsmith-python-sdk/{_sdk_version()}",
        "Content-Type": "application/json; charset=utf-8",
    }
    try:
        resp = (session or requests).request("POST", events_url.rstrip("/") + "/v1/events", headers=headers, json={"events": events}, timeout=timeout)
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


def refused(canary: CanaryResult | None) -> bool:
    """The ingest route said no (or did not answer): the counters cannot change that verdict."""
    return canary is not None and (canary.status is None or canary.status >= 400)


def count_events_sent(obs: Observation) -> int:
    """Everything the run pushed at the platform: exposures, conversions and the canary."""
    return obs.exposures_sent + obs.conversions_sent + (CANARY_EVENTS if obs.canary is not None else 0)


def cleanup_warning(obs: Observation) -> str | None:
    """What a failed cleanup leaves behind: an organisation the user has to delete by hand."""
    if not obs.cleanup_error:
        return None
    return f"warning: cleanup failed ({obs.cleanup_error}). Delete the organisation {obs.project_name} by hand."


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
    def __init__(self, api: FlagsmithApi, cfg: ScenarioConfig, sdk_factory: SdkFactory, sleep, clock, canary, compose=None, ingest=None) -> None:
        self.api, self.cfg, self.sdk_factory, self.sleep, self.clock, self.canary = api, cfg, sdk_factory, sleep, clock, canary
        self.compose: ComposeControl | None = compose
        self.ingest = ingest or post_events
        self.faults = frozenset(cfg.inject)
        self.stopped = False  # fault F8: the task processor is down and must be started again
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
        if "F9" in self.faults:  # no warehouse connection: read what the environment has instead of creating one
            found = api.list_warehouse_connections(env.api_key)
            conn = found[0] if found else None
        else:
            conn = api.create_warehouse_connection(env.api_key)
        if conn is not None and conn.status != "connected":
            conn = api.test_warehouse_connection(env.api_key, conn.id)
        obs.connection = conn
        if conn is None:
            return False  # nothing is built on a missing warehouse
        feature = api.create_feature(project.id, f"{name}_flag")
        self.feature_name = feature.name
        option = api.add_option(project.id, feature.id, None if "F7" in self.faults else OPTION, OPTION)
        metric = api.create_metric(env.api_key, f"{name}_metric", EVENT.title() if "F1" in self.faults else EVENT)
        experiment = api.create_experiment(env.api_key, f"{name}_exp", feature.id, metric.id, {option.id: OPTION_SHARE})
        self.experiment_id = experiment.id
        if "F4" not in self.faults:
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

    def _post_backdated(self, events_url: str, key: str, identifiers: list[str]) -> None:
        """Fault F6: the SDK cannot date an event, so conversions go straight to ingest, stamped before the first exposure."""
        stamp = int(time.time() * 1000) - BACKDATE_MS
        for start in range(0, len(identifiers), INGEST_BATCH):
            batch = [_event(EVENT, who, stamp) for who in identifiers[start : start + INGEST_BATCH]]
            self.ingest(events_url, key, batch)  # the reply is not judged here: hop 5 compares counts

    def _send(self) -> None:
        obs, cfg, faults = self.obs, self.cfg, self.faults
        events_url = cfg.server.rstrip("/") + "/nope/" if "F2" in faults else cfg.events_url  # F2: nobody listens there
        key = INVALID_KEY if "F3" in faults else self.env_key  # F3: the app holds a key that belongs to no environment
        sdk = self.sdk_factory(key, cfg.server.rstrip("/") + "/api/v1/", events_url)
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
            if "F6" in faults:
                self._post_backdated(events_url, key, converters)
            else:
                for identifier in converters:
                    sdk.track_event(EVENT, identifier=f"{identifier}_alt" if "F5" in faults else identifier)  # F5: another identity
            obs.conversions_sent = len(converters)
            obs.canary = self.canary(events_url, key, self.run_id, **({"invalid": True} if "F10" in faults else {}))
            sdk.flush_events()
        finally:
            try:
                sdk.close()
            except Exception:
                pass  # nothing left to lose: the cleanup below must still run

    def _read_events(self) -> None:
        obs, api = self.obs, self.api
        obs.events = api.get_warehouse_events(self.env_key)
        if refused(obs.canary):
            return  # the diagnosis goes by the canary's status, so a 60 s cache cannot change its answer
        if obs.events is None or obs.events.total != expected_events(self.ledger, obs.canary):
            self.sleep(MISMATCH_WAIT_S)
            obs.events_retry = api.get_warehouse_events(self.env_key, include_names=False)

    def _compute(self) -> None:
        obs, api, key, exp_id = self.obs, self.api, self.env_key, self.experiment_id
        if "F8" in self.faults:
            self.stopped = True  # set first: a stop that fails halfway must still be undone
            try:
                self.compose.stop(TASK_PROCESSOR)
            except NotRunning:
                self.stopped = False  # it was never ours to stop
                raise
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
        if self.stopped:  # first of all: the task processor is shared by every project on the instance
            try:
                self.compose.start(TASK_PROCESSOR)
            except Exception as exc:
                self.obs.restore_error = self._describe(exc)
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
    canary: Callable[..., CanaryResult] = send_canary,
    compose: ComposeControl | None = None,
    ingest: Callable[[str, str, list[dict]], CanaryResult] = post_events,
) -> tuple[Ledger | None, Observation]:
    """Run the scenario and return (what was sent, what was observed). Raises SafetyError before any call.

    `cfg.inject` plants faults (see faults.py). F8 needs `compose`; without it nothing is called and ValueError is raised.
    """
    check_write_target(cfg.server, cfg.allow_remote)
    check_write_target(cfg.events_url, cfg.allow_remote)  # the SDK writes there too
    if "F8" in cfg.inject and compose is None:
        raise ValueError("fault F8 stops the task processor, so it needs a compose control (--compose-file)")
    return _Run(api, cfg, sdk_factory, sleep, clock, canary, compose, ingest).go()
