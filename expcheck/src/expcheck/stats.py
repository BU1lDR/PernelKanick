"""The platform's documented statistics, recomputable from n, sum and sum_squares.

Formulas follow Flagsmith's own `stats.py` (delta method for the relative lift,
normal interval, chi-squared SRM). They are reimplemented here on purpose: the
oracle must never reuse the platform's output to produce the expected values.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import NormalDist
from typing import Sequence

Z = 1.959963984540054


@dataclass(frozen=True)
class VariantStats:
    n: int
    sum: float
    sum_squares: float

    @property
    def mean(self) -> float:
        return self.sum / self.n if self.n else 0.0

    @property
    def variance(self) -> float:
        """Sample variance (n - 1), floored at zero against rounding noise."""
        if self.n < 2:
            return 0.0
        return max(0.0, (self.sum_squares - self.n * self.mean**2) / (self.n - 1))


@dataclass(frozen=True)
class Inference:
    lift: float
    ci_low: float
    ci_high: float
    chance_to_win: float


def compare_to_control(control: VariantStats, treatment: VariantStats) -> Inference | None:
    """Relative lift of treatment over control; None when the platform leaves it undefined."""
    if control.n < 2 or treatment.n < 2 or control.mean <= 0:
        return None
    mc, mt = control.mean, treatment.mean
    lift = (mt - mc) / mc
    variance = treatment.variance / (treatment.n * mc**2) + mt**2 * control.variance / (control.n * mc**4)
    se = math.sqrt(variance)
    if se == 0:
        chance = 0.5 if lift == 0 else (1.0 if lift > 0 else 0.0)
        return Inference(lift, lift, lift, chance)
    return Inference(lift, lift - Z * se, lift + Z * se, NormalDist().cdf(lift / se))


def _chi2_sf(x: float, df: int) -> float:
    """Exact chi-squared survival function for integer degrees of freedom."""
    if x <= 0:
        return 1.0
    p = math.erfc(math.sqrt(x / 2)) if df % 2 else math.exp(-x / 2)
    for k in range(3 if df % 2 else 4, df + 1, 2):
        p += (x / 2) ** (k / 2 - 1) * math.exp(-x / 2) / math.gamma(k / 2)
    return min(1.0, p)


def srm_p_value(observed: Sequence[int], expected_shares: Sequence[float]) -> float | None:
    """Chi-squared p-value of the observed split against the configured shares.

    None for fewer than two arms, no observations, or a share that is not positive.
    """
    total = sum(observed)
    if len(observed) < 2 or len(observed) != len(expected_shares) or total <= 0 or min(expected_shares) <= 0:
        return None
    share_sum = sum(expected_shares)
    chi2 = sum((o - total * s / share_sum) ** 2 / (total * s / share_sum) for o, s in zip(observed, expected_shares))
    return _chi2_sf(chi2, len(observed) - 1)


def meets_floor(v: VariantStats, min_identities: int = 50, min_conversions: int = 5) -> bool:
    """The platform shows no interval below these per-arm floors."""
    return v.n >= min_identities and v.sum >= min_conversions


def verdict(inf: Inference) -> str:
    if inf.chance_to_win > 0.95:
        return "winning"
    if inf.chance_to_win < 0.05:
        return "losing"
    return "inconclusive"


def interval_spans_zero(inf: Inference) -> bool:
    return inf.ci_low <= 0 <= inf.ci_high
