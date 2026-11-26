import pytest

from expcheck.ledger import CANARY_EVENTS, Ledger, Record, build_ledger, converters_for
from expcheck.stats import VariantStats


@pytest.mark.parametrize(
    "n, rate, expected",
    [(30, 0.35, 11), (1, 0.5, 1), (10, 0.25, 3), (203, 0.2, 41), (197, 0.35, 69), (200, 0.2, 40), (200, 0.35, 70), (0, 0.2, 0), (5, 0.0, 0), (5, 1.0, 5)],
)
def test_converters_for_half_up(n, rate, expected):
    assert converters_for(n, rate) == expected


def arms(control, treatment):
    out = {f"c{i:04d}": "control" for i in range(control)}
    out.update({f"t{i:04d}": "treatment" for i in range(treatment)})
    return out


RATES = {"control": 0.2, "treatment": 0.35}


def test_build_ledger_converts_first_sorted_identifiers():
    ledger = build_ledger({"u03": "control", "u01": "control", "u02": "treatment", "u04": "treatment"}, {"control": 0.5, "treatment": 0.5}, "calc_done")
    assert ledger.identifiers_to_convert() == ["u01", "u02"]
    assert ledger.event == "calc_done"


def test_per_arm_counts_and_total():
    ledger = build_ledger(arms(203, 197), RATES, "calc_done")
    assert ledger.per_arm() == {"control": VariantStats(203, 41, 41), "treatment": VariantStats(197, 69, 69)}
    assert ledger.expected_event_total() == 510
    assert ledger.expected_event_total() + CANARY_EVENTS == 511


def test_floors_met_false_below_limits():
    assert not build_ledger(arms(49, 200), RATES, "e").floors_met()
    assert not build_ledger(arms(50, 50), {"control": 0.04, "treatment": 0.04}, "e").floors_met()
    assert build_ledger(arms(203, 197), RATES, "e").floors_met()


def test_floors_need_two_arms():
    assert not build_ledger(arms(400, 0), RATES, "e").floors_met()


def test_ledger_is_deterministic():
    assert build_ledger(arms(203, 197), RATES, "e") == build_ledger(arms(203, 197), RATES, "e")


def test_unknown_arm_has_no_rate():
    with pytest.raises(ValueError, match="mystery"):
        build_ledger({"u1": "mystery"}, RATES, "e")


def test_records_are_frozen_and_sorted():
    ledger = build_ledger({"b": "control", "a": "control"}, RATES, "e")
    assert [r.identifier for r in ledger.records] == ["a", "b"]
    assert isinstance(ledger, Ledger) and isinstance(ledger.records[0], Record)
    with pytest.raises(Exception):
        ledger.records[0].converted = True
