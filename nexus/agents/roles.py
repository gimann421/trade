"""The six NEXUS agents (v2.1 section 1). Each is a deterministic function of the same context, so a run is reproducible.

PRISM technicals/timing, ATLAS fundamentals/valuation/expected return, ORION portfolio construction/sizing/funding,
SENTINEL risk/tax/liquidity/correlation/implementation, HORIZON macro/catalysts/opportunity discovery, MERIDIAN CIO synthesis.

DATA HONESTY: the only feed is daily price/volume. ATLAS and HORIZON therefore use price-derived proxies for valuation, thesis durability
and catalysts, and say so; their confidence is capped. Plugging in a fundamentals/news feed raises that cap (planned, see V2_1_CHECKLIST).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from statistics import pstdev

from .features import correlation, lin
from .scoring import Score, combine

PROXY_CONFIDENCE_CAP = 0.45


@dataclass
class Ctx:
    regime: str
    bench: dict
    breadth: float
    feats: dict
    rets: dict
    port_rets: dict
    weights: dict
    nav: float
    ticket_usd: float
    held: set
    protected: frozenset
    basis_gain: dict          # instrument -> unrealised gain fraction (None when basis unknown)
    cost_bps: float


@dataclass
class AgentView:
    agent: str
    subject: str
    vote: str                 # BUY | HOLD | SELL
    confidence: float
    evidence: list
    counterargument: str
    uncertainty: str
    would_change_view: str
    dims: dict

    def to_dict(self) -> dict:
        d = dict(self.__dict__)
        d["confidence"] = round(self.confidence, 3)
        d["dims"] = {k: round(v, 2) for k, v in self.dims.items()}
        return d


def _vote(dims: dict) -> str:
    a = sum(dims.values()) / len(dims)
    return "BUY" if a >= 6.5 else ("SELL" if a <= 3.5 else "HOLD")


def prism(c: Ctx, s: str) -> AgentView:
    f = c.feats[s]
    timing = 0.4 * lin(f["mom6"], 0.0, 0.30) + 0.25 * (8.0 if f["trend200"] > 0 else 2.0) + 0.2 * (7.0 if f["sma50"] > f["sma200"] else 3.0)
    timing += 0.15 * (3.0 if (f["rsi14"] > 80 or f["ext50"] > 0.15) else 7.0)
    dims = {"timing": timing}
    ev = [f"6m momentum {f['mom6']:+.1%}", f"{f['trend200']:+.1%} vs 200d avg", f"RSI14 {f['rsi14']:.0f}, {f['ext50']:+.1%} vs 50d"]
    ctr = "extended above its 50-day average: entry may be chased" if f["ext50"] > 0.10 else "a trend can reverse without warning"
    return AgentView("PRISM", s, _vote(dims), 0.6, ev, ctr, "technical signals are noisy at monthly horizons",
                     "a close below the 200-day average, or momentum turning negative", dims)


def atlas(c: Ctx, s: str) -> AgentView:
    f = c.feats[s]
    m = f["mom12"] if f["mom12"] is not None else f["mom6"] * 1.6
    exp_ret = 0.06 + 0.30 * max(-0.5, min(0.8, m))          # equity premium plus a shrunk share of trailing return (proxy, not a forecast)
    growth = lin(exp_ret, 0.03, 0.26)
    valuation = 6.5 - 5.0 * lin(f["trend200"], 0.15, 0.45) / 10 + (1.5 if (f["trend200"] > 0 and -0.15 < f["dd252"] < -0.04) else 0.0)
    durability = 0.6 * lin(f["pos_months"], 0.5, 0.8) + 0.4 * lin(f["ann_ret"] / max(f["vol60"], 0.05), 0.0, 1.5)
    dims = {"growth": growth, "valuation": max(0.0, min(10.0, valuation)), "durability": durability}
    ev = [f"expected return proxy {exp_ret:.1%}/yr (shrunk trailing return, not fundamentals)", f"{f['pos_months']:.0%} of recent months positive",
          f"{f['trend200']:+.1%} above long-run average"]
    return AgentView("ATLAS", s, _vote(dims), min(PROXY_CONFIDENCE_CAP, 0.4), ev,
                     "no earnings, revenue or valuation-multiple data: price history is a weak stand-in for value",
                     "fundamentals feed absent; valuation and durability are proxies",
                     "earnings or valuation data contradicting the price trend", dims)


def orion(c: Ctx, s: str) -> AgentView:
    w = c.weights.get(s, 0.0)
    corr = correlation(c.rets[s], c.port_rets) if c.port_rets and s in c.rets else None
    fit = 6.5
    ev = [f"current weight {w:.1%}"]
    if corr is not None:
        fit += 2.0 * (0.5 - corr) / 0.5 if corr > 0.5 else 2.0 * (0.5 - corr) / 1.0
        ev.append(f"correlation to portfolio {corr:.2f}")
    fit -= 6.0 * max(0.0, w - 0.05)                         # marginal growth contribution falls as the position grows
    dims = {"fit": max(0.0, min(10.0, fit))}
    return AgentView("ORION", s, _vote(dims), 0.55 if corr is not None else 0.35, ev,
                     "a high-conviction name can justify a larger weight than diversification suggests",
                     "correlation is estimated from about six months of daily returns",
                     "a large change in the portfolio's mix, or the position reaching the weight limit", dims)


def sentinel(c: Ctx, s: str) -> AgentView:
    f = c.feats[s]
    size_cost_pct = c.cost_bps / 100.0 + 0.1 * min(5.0, c.ticket_usd / max(f["adv_usd"], 1.0) * 100)
    liquidity = 0.6 * lin(math.log10(max(f["adv_usd"], 1.0)), 6.0, 8.5) + 0.4 * (10.0 - lin(size_cost_pct, 0.05, 1.0))
    g = c.basis_gain.get(s)
    tax_fin = 8.0 if s not in c.held else (6.0 if g is None else 6.0 + 3.0 * max(0.0, min(0.5, g)) / 0.5 + (0.5 if g < 0 else 0.0))
    asym = 0.5 * lin(f["ann_ret"] / max(f["vol60"], 0.05), 0.0, 1.5) + 0.5 * (10.0 - lin(-f["dd252"], 0.05, 0.35))
    dims = {"liquidity": liquidity, "tax_fin": tax_fin, "asymmetry": asym}
    ev = [f"daily dollar volume ${f['adv_usd']/1e6:,.0f}M", f"60d volatility {f['vol60']:.0%}", f"{f['dd252']:+.1%} from 1y high"]
    return AgentView("SENTINEL", s, _vote(dims), 0.6, ev, "volatility is a sizing input here, not a veto",
                     "tax status and lots are assumptions", "a liquidity collapse or a much larger intended size", dims)


def horizon(c: Ctx, s: str) -> AgentView:
    f = c.feats[s]
    rs = f["mom6"] - c.bench["mom6"]
    catalyst = 0.7 * lin(rs, -0.10, 0.25) + 0.3 * lin(c.breadth, 0.3, 0.8)
    dims = {"catalyst": catalyst}
    ev = [f"regime {c.regime}", f"6m relative strength vs benchmark {rs:+.1%}", f"universe breadth {c.breadth:.0%}"]
    return AgentView("HORIZON", s, _vote(dims), min(PROXY_CONFIDENCE_CAP, 0.35), ev,
                     "no news, earnings-date or macro-calendar feed: relative strength stands in for catalysts",
                     "catalysts are not observed directly", "a scheduled event, news or a regime change", dims)


def evaluate(c: Ctx, s: str) -> tuple[Score, list[AgentView]]:
    views = [prism(c, s), atlas(c, s), orion(c, s), sentinel(c, s), horizon(c, s)]
    dims: dict = {}
    for v in views:
        dims.update(v.dims)
    f = c.feats[s]
    pen = {"volatility": 0.8 * lin(f["vol60"], 0.35, 0.90) / 10.0 * 1.0}
    conf = sum(v.confidence for v in views) / len(views)
    return combine(dims, pen, conf), views


def disagreement(views: list[AgentView]) -> float:
    x = [{"BUY": 1, "HOLD": 0, "SELL": -1}[v.vote] for v in views]
    return pstdev(x) if len(x) > 1 else 0.0
