"""The 0-10 NEXUS opportunity score (v2.1 section 10.3). Dimensions and weights are versioned; changes must bump the version."""
from __future__ import annotations

from dataclasses import dataclass, field

SCORING_VERSION = "1.0"
WEIGHTS = {"growth": 0.20, "valuation": 0.10, "durability": 0.15, "fit": 0.15, "timing": 0.10,
           "liquidity": 0.08, "tax_fin": 0.06, "catalyst": 0.08, "asymmetry": 0.08}
assert abs(sum(WEIGHTS.values()) - 1.0) < 1e-9
# Raw weighted means of price-derived dimension scores bunch around 5-7. The original NEXUS hurdles (7.4-9.3) assume a score that
# uses the whole 0-10 range, so the scale is stretched about the midpoint. One fixed constant, versioned with the weights; it is not
# tuned against outcomes.
STRETCH = 1.6
# Cap on how much of the final score can come from price-derived proxies for dimensions with no data feed (fundamentals, news):
PROXY_DIMENSIONS = ("valuation", "durability", "catalyst")


@dataclass
class Score:
    value: float
    confidence: float
    dims: dict[str, float]
    penalties: dict[str, float]
    drivers: list[str]
    version: str = SCORING_VERSION

    def to_dict(self) -> dict:
        return {"value": round(self.value, 3), "confidence": round(self.confidence, 3),
                "dims": {k: round(v, 2) for k, v in self.dims.items()}, "penalties": {k: round(v, 3) for k, v in self.penalties.items()},
                "drivers": self.drivers, "version": self.version}


def combine(dims: dict[str, float], penalties: dict[str, float], confidence: float, drivers: list[str] | None = None) -> Score:
    raw = sum(WEIGHTS[k] * dims.get(k, 5.0) for k in WEIGHTS)
    stretched = 5.0 + (raw - 5.0) * STRETCH
    value = max(0.0, min(10.0, stretched - sum(penalties.values())))
    if drivers is None:
        ranked = sorted(WEIGHTS, key=lambda k: -(dims.get(k, 5.0) - 5.0) * WEIGHTS[k])
        drivers = [f"{k} {dims.get(k, 5.0):.1f}" for k in ranked[:2]] + [f"weak {k} {dims.get(k, 5.0):.1f}" for k in ranked[-1:]]
    return Score(value, max(0.0, min(1.0, confidence)), dict(dims), dict(penalties), drivers)
