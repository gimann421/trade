"""Dynamic action hurdles (v2.1 section 2). The regime table is the starting point; MERIDIAN may adjust with a stated reason.

Adjustments are few, individually bounded, and the total is capped, so penalties can never be piled on until no trade can pass.
"""
from __future__ import annotations

from dataclasses import dataclass, field

REGIME_HURDLES = {"Panic": 7.4, "Crisis": 7.6, "Risk-Off": 8.0, "Cautious/Transitional": 8.3, "Normal": 8.5,
                  "Constructive": 8.7, "Risk-On": 9.0, "Euphoric/Crowded": 9.3}
MAX_TOTAL_ADJUSTMENT = 0.8
MIN_EDGE = 1.0          # minimum score-point edge of the opportunity over its exact funding source, after friction and taxes (config; documented assumption)


@dataclass
class Hurdle:
    regime: str
    base: float
    adjustments: list[dict] = field(default_factory=list)
    final: float = 0.0
    explanation: str = ""

    def to_dict(self) -> dict:
        return {"regime": self.regime, "base": self.base, "adjustments": self.adjustments, "final": round(self.final, 3),
                "explanation": self.explanation, "min_edge": MIN_EDGE}


def classify_regime(bench: dict, breadth: float) -> tuple[str, list[str]]:
    """Regime from the benchmark's own price action and universe breadth (share of names above their 200-day average)."""
    t, dd, v20 = bench["trend200"], bench["dd252"], bench["vol20"]
    why = [f"benchmark {t:+.1%} vs 200d avg, {dd:+.1%} from 1y high, 20d vol {v20:.0%}, breadth {breadth:.0%}"]
    if dd < -0.20 and v20 > 0.35:
        return "Panic", why
    if dd < -0.15 or (v20 > 0.30 and t < 0):
        return "Crisis", why
    if t < 0:
        return "Risk-Off", why
    if t > 0.15 and breadth > 0.85:
        return "Euphoric/Crowded", why
    if t > 0.08 and breadth > 0.75 and v20 < 0.16:
        return "Risk-On", why
    if t > 0.04 and breadth > 0.60:
        return "Constructive", why
    if t < 0.02 or breadth < 0.40 or bench["sma50"] < bench["sma200"]:
        return "Cautious/Transitional", why
    return "Normal", why


def compute_hurdle(regime: str, bench_dd: float, n_clear_base: int, cash_weight: float, disagreement: float,
                   consecutive_no_trade: int, breadth: float) -> Hurdle:
    base = REGIME_HURDLES[regime]
    adj: list[dict] = []

    def add(name: str, delta: float, reason: str):
        adj.append({"name": name, "delta": delta, "reason": reason})

    if bench_dd < -0.20:
        add("broad dislocation", -0.5, f"benchmark {bench_dd:.0%} from its high: broad selling creates mispricing")
    elif bench_dd < -0.12:
        add("broad dislocation", -0.3, f"benchmark {bench_dd:.0%} from its high")
    if n_clear_base >= 5:
        add("opportunity breadth", +0.2, f"{n_clear_base} names already clear the base hurdle: be selective")
    if cash_weight > 0.15:
        add("portfolio deficiency", -0.2, f"cash is {cash_weight:.0%} of the portfolio: under-invested for a growth objective")
    if disagreement > 0.85:
        add("uncertainty", +0.2, f"agents disagree strongly (dispersion {disagreement:.2f})")
    if breadth > 0.90 and regime != "Euphoric/Crowded":
        add("crowding", +0.1, f"breadth {breadth:.0%}: crowded tape")
    if consecutive_no_trade >= 5 and not any(a["delta"] < 0 and a["name"] == "cost of waiting" for a in adj):
        add("cost of waiting", -0.2, f"{consecutive_no_trade} consecutive runs without action: waiting has an opportunity cost")
    total = sum(a["delta"] for a in adj)
    capped = max(-MAX_TOTAL_ADJUSTMENT, min(MAX_TOTAL_ADJUSTMENT, total))
    h = Hurdle(regime, base, adj, base + capped)
    parts = "; ".join(f"{a['name']} {a['delta']:+.1f} ({a['reason']})" for a in adj) or "no adjustments"
    h.explanation = (f"{regime} starting hurdle {base:.1f}; {parts}"
                     + (f"; total capped from {total:+.1f} to {capped:+.1f}" if capped != total else "")
                     + f". Taxes and friction are counted in the funding-source comparison, not here, to avoid double counting.")
    return h
