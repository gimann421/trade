"""Exact funding-source comparison with tax and friction (v2.1 sections 2 and 4; v2.0 section 10.2).

Every buy names its source: reserve cash, or a specific holding to sell. The opportunity must beat that source by MIN_EDGE score points
AFTER the costs of buying and of selling the source (spread, slippage, estimated tax). Costs become points at COST_PER_POINT.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

COST_PER_POINT = 0.02          # a 2% round-trip cost is worth one score point (calibration constant, versioned with the score)
ASSUMED_TAX_RATE = 0.20        # blended federal estimate; taxable status and lot dates are UNKNOWN, so this is a labelled assumption
ASSUMED_GAIN_WHEN_BASIS_UNKNOWN = 0.30
CASH_BASE_SCORE = 4.5          # a reserve earning roughly the short rate is worth less than a growth asset at the hurdle
CASH_REGIME_ADJ = {"Panic": 0.2, "Crisis": 0.6, "Risk-Off": 0.8, "Cautious/Transitional": 0.3, "Normal": 0.0,
                   "Constructive": 0.0, "Risk-On": 0.0, "Euphoric/Crowded": 0.8}


def cash_score(regime: str) -> float:
    return CASH_BASE_SCORE + CASH_REGIME_ADJ.get(regime, 0.0)


def points(cost_fraction: float) -> float:
    return cost_fraction / COST_PER_POINT


@dataclass
class Source:
    kind: str                    # CASH | HOLDING
    subject: str
    score: float
    available_usd: float
    friction_pts: float = 0.0
    tax_usd: float = 0.0
    cost_usd: float = 0.0
    notes: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"kind": self.kind, "subject": self.subject, "score": round(self.score, 2), "available_usd": round(self.available_usd, 2),
                "friction_pts": round(self.friction_pts, 3), "tax_usd": round(self.tax_usd, 2), "cost_usd": round(self.cost_usd, 2), "notes": self.notes}


def tax_estimate(sell_value: Decimal, basis_value: Decimal | None) -> tuple[float, str]:
    """Estimated tax on selling ``sell_value`` of a position whose cost for that portion is ``basis_value`` (None = unknown)."""
    v = float(sell_value)
    if basis_value is None:
        gain, note = v * ASSUMED_GAIN_WHEN_BASIS_UNKNOWN / (1 + ASSUMED_GAIN_WHEN_BASIS_UNKNOWN), "basis unknown: assumed 30% embedded gain"
    else:
        gain, note = v - float(basis_value), "from recorded cost basis"
    tax = max(0.0, gain) * ASSUMED_TAX_RATE           # losses are not credited here: conservative, harvest value is reported separately
    return tax, f"{note}; tax rate {ASSUMED_TAX_RATE:.0%} assumed"


def holding_source(subject: str, score: float, qty: Decimal, price: Decimal, basis_per_share: Decimal | None, cost_bps: float) -> Source:
    value = qty * price
    tax, note = tax_estimate(value, None if basis_per_share is None else qty * basis_per_share)
    cost = float(value) * cost_bps / 10_000
    friction = points((tax + cost) / float(value)) if value > 0 else 0.0
    return Source("HOLDING", subject, score, float(value), friction, tax, cost, [note])


def edge(opp_score: float, buy_cost_fraction: float, src: Source) -> float:
    return opp_score - points(buy_cost_fraction) - src.score - src.friction_pts
