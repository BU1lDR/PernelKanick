"""Scripted stand-ins for the REST client, the SDK and the clock.

Every call lands in one shared `trace` list (`api.<method>`, `sdk.<method>`, `sleep`), so a test
can assert the order of calls across the three.
"""

from __future__ import annotations

import types
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

import requests
from flagsmith.exceptions import FlagsmithAPIError

from expcheck.api import (
    Environment,
    Experiment,
    ExperimentExposures,
    ExperimentResults,
    Feature,
    Metric,
    Option,
    Organisation,
    Project,
    WarehouseConnection,
    WarehouseEvents,
)
from expcheck.stats import Inference, VariantStats
from tests.unit.fake_session import ENV_KEY, VERSION

T0 = datetime(2026, 11, 26, 6, 0, 0, tzinfo=timezone.utc)
T1 = T0 + timedelta(seconds=4)
NAMES = ("$flag_exposure", "calc_done", "expcheck_canary")
# What the platform shows for control 203/41 against treatment 197/69. Computed by hand with math only (not by expcheck.stats),
# so a test that compares the two has an independent referee.
CLEAN_INFERENCE = Inference(0.7341834839668193, 0.15511442695765298, 1.3132525409759856, 0.9935220065587798)
CLEAN_SRM_P = 0.7641771556220948  # the split 203 / 197 against 50 / 50


def pending_results() -> ExperimentResults:
    return ExperimentResults(None, T0, None, False, {}, None, None)


def done_results() -> ExperimentResults:
    arms = {"control": VariantStats(203, 41, 41), "treatment": VariantStats(197, 69, 69)}
    return ExperimentResults(T1, T0, None, False, arms, None, CLEAN_INFERENCE)  # no SRM: the platform reports none for these experiments


def pending_exposures() -> ExperimentExposures:
    return ExperimentExposures(None, T0, None, False, None, {})


def done_exposures() -> ExperimentExposures:
    return ExperimentExposures(T1, T0, None, False, 0, {"control": 203, "treatment": 197})


def http_error(status: int) -> FlagsmithAPIError:
    """What the real SDK raises for a refused key: FlagsmithAPIError caused by a requests.HTTPError."""
    err = FlagsmithAPIError("Unable to get valid response from Flagsmith API.")
    err.__cause__ = requests.HTTPError(f"{status} Client Error", response=types.SimpleNamespace(status_code=status))
    return err


class FakeClock:
    """`sleep` advances `now`; `trace` (if given) records each sleep as `sleep(<seconds>)`."""

    def __init__(self, trace: list[str] | None = None) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []
        self._trace = trace

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        if self._trace is not None:
            self._trace.append(f"sleep({seconds:g})")


def _next(script: list):
    """Pop the next scripted answer; the last one repeats forever."""
    return script.pop(0) if len(script) > 1 else script[0]


class FakeApi:
    """The FlagsmithApi surface the scenario driver uses. `raises[method]` makes that method raise."""

    def __init__(self, trace: list[str] | None = None) -> None:
        self.trace = trace if trace is not None else []
        self.log: list[tuple[str, tuple, dict]] = []
        self.raises: dict[str, BaseException] = {}
        self.probe_result: tuple = (200, None, VERSION)
        self.connection_status = "connected"
        self.experiment_status = "running"
        self.totals = [511]
        self.names = NAMES
        self.results = [done_results()]
        self.exposures = [done_exposures()]
        self.results_refresh = [202]
        self.exposures_refresh = [202]
        self._options: list[Option] = []
        self._metric: Metric | None = None
        self._connection: WarehouseConnection | None = None

    @property
    def calls(self) -> int:
        return len(self.log)

    def args_of(self, method: str) -> list[tuple[tuple, dict]]:
        return [(a, k) for m, a, k in self.log if m == method]

    def _hit(self, method: str, *args, **kw) -> None:
        self.trace.append(f"api.{method}")
        self.log.append((method, args, kw))
        if method in self.raises:
            raise self.raises[method]

    def probe(self):
        self._hit("probe")
        return self.probe_result

    def create_organisation(self, name):
        self._hit("create_organisation", name)
        return Organisation(1, name)

    def create_project(self, organisation_id, name):
        self._hit("create_project", organisation_id, name)
        return Project(2, name, organisation_id)

    def create_environment(self, project_id, name):
        self._hit("create_environment", project_id, name)
        return Environment(3, name, ENV_KEY)

    def create_warehouse_connection(self, env_key):
        self._hit("create_warehouse_connection", env_key)
        self._connection = WarehouseConnection(4, "postgres", self.connection_status, "flagsmith_database")
        return self._connection

    def list_warehouse_connections(self, env_key):
        self._hit("list_warehouse_connections", env_key)
        return [self._connection] if self._connection else []

    def test_warehouse_connection(self, env_key, connection_id):
        self._hit("test_warehouse_connection", env_key, connection_id)
        return WarehouseConnection(4, "postgres", self.connection_status, "flagsmith_database")

    def create_feature(self, project_id, name):
        self._hit("create_feature", project_id, name)
        return Feature(5, name, ())

    def add_option(self, project_id, feature_id, key, value):
        self._hit("add_option", project_id, feature_id, key, value)
        option = Option(6, key, value)
        self._options.append(option)
        return option

    def create_metric(self, env_key, name, event):
        self._hit("create_metric", env_key, name, event)
        self._metric = Metric(7, name, event)
        return self._metric

    def create_experiment(self, env_key, name, feature_id, metric_id, option_allocations):
        self._hit("create_experiment", env_key, name, feature_id, metric_id, dict(option_allocations))
        return Experiment(8, name, "created", feature_id, None)

    def start_experiment(self, env_key, experiment_id):
        self._hit("start_experiment", env_key, experiment_id)
        return Experiment(experiment_id, "exp", "running", 5, T0)

    def get_feature(self, project_id, feature_id):
        self._hit("get_feature", project_id, feature_id)
        return Feature(feature_id, "flag", tuple(self._options))

    def list_metrics(self, env_key):
        self._hit("list_metrics", env_key)
        return [self._metric] if self._metric else []

    def get_experiment(self, env_key, experiment_id):
        self._hit("get_experiment", env_key, experiment_id)
        return Experiment(experiment_id, "exp", self.experiment_status, 5, T0)

    def get_warehouse_events(self, env_key, include_names=True):
        self._hit("get_warehouse_events", env_key, **({} if include_names else {"include_names": False}))
        return WarehouseEvents(_next(self.totals), self.names if include_names else ())

    def refresh_results(self, env_key, experiment_id):
        self._hit("refresh_results", env_key, experiment_id)
        return _next(self.results_refresh)

    def refresh_exposures(self, env_key, experiment_id):
        self._hit("refresh_exposures", env_key, experiment_id)
        return _next(self.exposures_refresh)

    def get_results(self, env_key, experiment_id):
        self._hit("get_results", env_key, experiment_id)
        return _next(self.results)

    def get_exposures(self, env_key, experiment_id):
        self._hit("get_exposures", env_key, experiment_id)
        return _next(self.exposures)

    def delete_organisation(self, org):
        self._hit("delete_organisation", org)


class FakeCompose:
    """Stands in for ComposeControl: records stop/start in `calls` and the shared trace."""

    def __init__(self, trace: list[str] | None = None) -> None:
        self.trace = trace if trace is not None else []
        self.calls: list[tuple[str, str]] = []
        self.fail_stop: BaseException | None = None
        self.fail_start: BaseException | None = None

    def stop(self, service: str) -> None:
        self.trace.append(f"compose.stop({service})")
        self.calls.append(("stop", service))
        if self.fail_stop is not None:
            raise self.fail_stop

    def start(self, service: str) -> None:
        self.trace.append(f"compose.start({service})")
        self.calls.append(("start", service))
        if self.fail_start is not None:
            raise self.fail_start


@dataclass
class FakeExperimentMeta:
    in_experiment: bool = True
    id: int = 8


@dataclass
class FakeFlag:
    variant: str | None
    enabled: bool = True
    experiment: FakeExperimentMeta | None = field(default_factory=FakeExperimentMeta)


def split_at(control: int) -> Callable[[int], str]:
    """Identities 0..control-1 land in control, the rest in treatment."""
    return lambda index: "control" if index < control else "treatment"


class FakeSdk:
    """`arm_of(index)` returns the arm (or None for 'in no arm'); `fail(index)` returns an exception to raise."""

    def __init__(
        self,
        trace: list[str] | None = None,
        arm_of: Callable[[int], str | None] = split_at(203),
        fail: Callable[[int], BaseException | None] | None = None,
    ) -> None:
        self.trace = trace if trace is not None else []
        self.arm_of = arm_of
        self.fail = fail
        self.override: dict[int, FakeFlag] = {}  # index -> the exact flag to return
        self.tracked: list[tuple[str, str | None]] = []

    def get_experiment_flag(self, feature_name, identifier):
        self.trace.append("sdk.get_experiment_flag")
        index = int(identifier[-4:])
        if self.fail and (err := self.fail(index)) is not None:
            raise err
        if index in self.override:
            return self.override[index]
        arm = self.arm_of(index)
        if arm is None:
            return FakeFlag(None, experiment=FakeExperimentMeta(in_experiment=False))
        return FakeFlag(arm)

    def track_event(self, event, identifier=None, **_):
        self.trace.append("sdk.track_event")
        self.tracked.append((event, identifier))

    def flush_events(self):
        self.trace.append("sdk.flush_events")

    def close(self):
        self.trace.append("sdk.close")
