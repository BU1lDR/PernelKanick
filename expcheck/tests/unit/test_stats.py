import pytest

from expcheck.stats import (
    Inference,
    VariantStats,
    compare_to_control,
    interval_spans_zero,
    meets_floor,
    srm_p_value,
    verdict,
)

TOL = 5e-4


def check(inf, lift, lo, hi, chance):
    assert inf is not None
    assert inf.lift == pytest.approx(lift, abs=TOL)
    assert inf.ci_low == pytest.approx(lo, abs=TOL)
    assert inf.ci_high == pytest.approx(hi, abs=TOL)
    assert inf.chance_to_win == pytest.approx(chance, abs=TOL)


def test_worked_example():
    check(compare_to_control(VariantStats(100, 20, 20), VariantStats(100, 30, 30)), 0.5, -0.2436, 1.2436, 0.9062)


def test_default_scenario_expected():
    check(compare_to_control(VariantStats(200, 40, 40), VariantStats(200, 70, 70)), 0.75, 0.1616, 1.3384, 0.9938)


def test_realised_split_example():
    check(compare_to_control(VariantStats(203, 41, 41), VariantStats(197, 69, 69)), 0.7342, 0.1551, 1.3133, 0.9935)


def test_aa_spans_zero():
    inf = compare_to_control(VariantStats(200, 40, 40), VariantStats(200, 40, 40))
    check(inf, 0.0, -0.3930, 0.3930, 0.5)
    assert interval_spans_zero(inf)


def test_undefined_cases_return_none():
    assert compare_to_control(VariantStats(100, 0, 0), VariantStats(100, 30, 30)) is None
    assert compare_to_control(VariantStats(1, 1, 1), VariantStats(100, 30, 30)) is None
    assert compare_to_control(VariantStats(100, 20, 20), VariantStats(1, 1, 1)) is None


def test_zero_standard_error():
    assert compare_to_control(VariantStats(100, 100, 100), VariantStats(100, 0, 0)) == Inference(-1.0, -1.0, -1.0, 0.0)
    both = compare_to_control(VariantStats(100, 100, 100), VariantStats(100, 100, 100))
    assert both.lift == 0.0 and both.chance_to_win == 0.5


def test_variance_is_sample_variance_floored_at_zero():
    assert VariantStats(100, 20, 20).variance == pytest.approx(16 / 99)
    assert VariantStats(1, 1, 1).variance == 0.0
    assert VariantStats(0, 0, 0).mean == 0.0
    assert VariantStats(10, 10, 9.9999999).variance == 0.0  # rounding noise never goes negative


def test_srm_values():
    assert srm_p_value([203, 197], [0.5, 0.5]) == pytest.approx(0.7642, abs=TOL)
    assert srm_p_value([150, 250], [0.5, 0.5]) < 1e-6
    assert srm_p_value([100, 100], [0.5, 0.5]) == pytest.approx(1.0)
    assert srm_p_value([100], [1.0]) is None
    assert srm_p_value([0, 0], [0.5, 0.5]) is None
    assert srm_p_value([60, 40], [0.5, 0.0]) is None


def test_srm_three_arms():
    assert srm_p_value([100, 100, 100], [1 / 3] * 3) == pytest.approx(1.0)


def test_srm_normalises_shares():
    assert srm_p_value([203, 197], [50, 50]) == pytest.approx(srm_p_value([203, 197], [0.5, 0.5]))


def test_srm_four_arms_matches_closed_form():
    # df = 3: p = erfc(sqrt(x/2)) + sqrt(2x/pi) * exp(-x/2); chi2 = 20/25 + ... computed by hand for [30, 20, 25, 25] vs equal shares
    import math

    obs, e = [30, 20, 25, 25], 25.0
    x = sum((o - e) ** 2 / e for o in obs)
    expected = math.erfc(math.sqrt(x / 2)) + math.sqrt(2 * x / math.pi) * math.exp(-x / 2)
    assert srm_p_value(obs, [0.25] * 4) == pytest.approx(expected)


@pytest.mark.parametrize(
    "chance, expected",
    [(0.9501, "winning"), (0.95, "inconclusive"), (0.05, "inconclusive"), (0.0499, "losing")],
)
def test_verdict_boundaries(chance, expected):
    assert verdict(Inference(0.1, -1.0, 1.0, chance)) == expected


def test_meets_floor():
    assert meets_floor(VariantStats(50, 5, 5))
    assert not meets_floor(VariantStats(49, 5, 5))
    assert not meets_floor(VariantStats(50, 4, 4))


def test_interval_edges():
    assert interval_spans_zero(Inference(0.1, 0.0, 0.2, 0.9))
    assert not interval_spans_zero(Inference(0.1, 0.0001, 0.2, 0.9))
