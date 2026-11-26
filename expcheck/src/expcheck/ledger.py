"""The oracle: who was exposed, who converts, and the counts the platform must show.

Everything here is a pure function of the inputs: no random numbers, no platform output.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Mapping

from expcheck.stats import VariantStats, meets_floor

CANARY_EVENTS = 1


def converters_for(n: int, rate: float) -> int:
    """How many of n identities convert at `rate`, rounding half up (never Python round)."""
    return math.floor(rate * n + 0.5)


@dataclass(frozen=True)
class Record:
    identifier: str
    arm: str
    converted: bool


@dataclass(frozen=True)
class Ledger:
    records: tuple[Record, ...]
    event: str

    def per_arm(self) -> dict[str, VariantStats]:
        """Expected platform counts: n identities, conversions as sum and sum_squares."""
        counts: dict[str, list[int]] = {}
        for r in self.records:
            n_conv = counts.setdefault(r.arm, [0, 0])
            n_conv[0] += 1
            n_conv[1] += r.converted
        return {arm: VariantStats(n, c, c) for arm, (n, c) in counts.items()}

    def identifiers_to_convert(self) -> list[str]:
        return sorted(r.identifier for r in self.records if r.converted)

    def expected_event_total(self) -> int:
        """Exposures plus conversions; the canary event is not included."""
        return len(self.records) + sum(r.converted for r in self.records)

    def floors_met(self) -> bool:
        arms = self.per_arm()
        return len(arms) >= 2 and all(meets_floor(v) for v in arms.values())


def build_ledger(arm_of: Mapping[str, str], rates: Mapping[str, float], event: str) -> Ledger:
    """Per arm, the first identifiers in sorted order convert, as many as the rate says."""
    by_arm: dict[str, list[str]] = {}
    for identifier, arm in arm_of.items():
        if arm not in rates:
            raise ValueError(f"no conversion rate for arm {arm!r}")
        by_arm.setdefault(arm, []).append(identifier)
    records = []
    for arm, ids in by_arm.items():
        ids.sort()
        k = converters_for(len(ids), rates[arm])
        records += [Record(i, arm, idx < k) for idx, i in enumerate(ids)]
    return Ledger(tuple(sorted(records, key=lambda r: r.identifier)), event)
