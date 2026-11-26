"""A fully passing run, ready to be tweaked one fact at a time.

`clean_observation()` is what a healthy instance shows after `clean_ledger()` was sent:
400 identities (203 control, 197 treatment), 110 conversions, one canary, 511 events.
"""

from __future__ import annotations

from expcheck.api import ExperimentExposures, ExperimentResults, Metric, Option, WarehouseConnection, WarehouseEvents
from expcheck.ledger import Ledger, build_ledger
from expcheck.scenario import CanaryResult, EvalResult, Observation, expected_events
from tests.unit.fakes import CLEAN_INFERENCE, NAMES, T0, T1


def clean_ledger(control: int = 203, treatment: int = 197, control_rate: float = 0.20, treatment_rate: float = 0.35) -> Ledger:
    arms = {f"expcheck_ab12cd34_{i:04d}": "control" if i < control else "treatment" for i in range(control + treatment)}
    return build_ledger(arms, {"control": control_rate, "treatment": treatment_rate}, "calc_done")


def clean_observation(ledger: Ledger | None = None) -> Observation:
    ledger = ledger or clean_ledger()
    arms = ledger.per_arm()
    canary = CanaryResult(202, 1, (), None)
    return Observation(
        server_version="2.295.2",
        instance_status=200,
        connection=WarehouseConnection(4, "postgres", "connected", "flagsmith_database"),
        options=(Option(6, "treatment", "treatment"),),
        metric=Metric(7, "expcheck_ab12cd34_metric", "calc_done"),
        experiment_status="running",
        evaluations={r.identifier: EvalResult(r.arm, True) for r in ledger.records},
        exposures_sent=len(ledger.records),
        conversions_sent=sum(r.converted for r in ledger.records),
        canary=canary,
        events=WarehouseEvents(expected_events(ledger, canary), NAMES),
        results_refresh_status=202,
        exposures_refresh_status=202,
        results=ExperimentResults(T1, T0, None, False, dict(arms), None, CLEAN_INFERENCE),  # the default ledger only; other ledgers pass their own
        exposures=ExperimentExposures(T1, T0, None, False, 0, {arm: v.n for arm, v in arms.items()}),
        compute_seconds=4.1,
    )
