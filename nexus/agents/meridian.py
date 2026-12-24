"""MERIDIAN: the CIO synthesis and final portfolio decision (v2.1). One full run = observe, score, compare, decide, size, fund, record, execute.

Executes ONLY in SHADOW and PAPER_SLEEVE ledgers through the existing simulator path (``propose_order``: data gate, deterministic risk gate,
timestamped decision event). Hard vetoes are limited to the v2.1 list; everything else (volatility, uncertainty, concentration,
disagreement) shapes score, size and rationale but never blocks.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from decimal import ROUND_DOWN, ROUND_UP, Decimal

from ..accounting import ZERO, state_from_entries
from ..domain.enums import EventType, LedgerKind, OrderState
from ..errors import NexusError, StaleOrInvalidDataError
from ..ideas import iid
from ..ingestion import DecisionDataGate, bars_known_at
from ..orders import OrderRequest, current_state, load_sim_config, propose_order
from ..store import Store
from ..timeutil import to_iso
from . import features as F
from .funding import Source, cash_score, edge, holding_source, points
from .hurdles import MIN_EDGE, REGIME_HURDLES, classify_regime, compute_hurdle
from .roles import Ctx, disagreement, evaluate
from .scoring import SCORING_VERSION

DECISIONS = ("BUY / ADD", "SELL / REDUCE", "ROTATE", "REBALANCE", "HEDGE", "HOLD / MAINTAIN", "WAIT FOR A SPECIFIC TRIGGER", "NO ACTION")
MIN_TRADE_USD = Decimal("250")
CASH_FLOOR = 0.02
BASE_WEIGHT = 0.05
TRIM_BAND = 0.12                # a non-protected name above this is trimmed back to the position limit (a configured hard limit)
AGENT = "MERIDIAN"


def _stamp(store: Store, now: datetime) -> datetime:
    return max(now, store._clock())


def _blocked(rec: dict) -> bool:
    return bool(rec.get("blocked_by_data")) or rec.get("regime") == "Unclassified"      # (older records lacked the flag)


def _sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def _sym(i: str) -> str:
    return i.split(":")[-1]


def position_limit(store: Store) -> float:
    return float((store.config.risk_limits.get("owner_limits") or {}).get("max_position_weight") or 0.10)


def _size(score: float, hurdle: float, vol60: float, conf: float, cap: float) -> float:
    conv = max(0.6, min(1.6, 1 + (score - hurdle) / max(10 - hurdle, 0.5)))
    volm = max(0.6, min(1.25, 0.20 / max(vol60, 0.05)))
    return min(cap, BASE_WEIGHT * conv * volm * (0.7 + 0.6 * conf))


def _prior_no_trade_streak(store: Store, account_id: str) -> int:
    n = 0
    for r in store.conn.execute("SELECT decision_type FROM meridian_runs WHERE account_id=? AND record_json NOT LIKE '%\"blocked_by_data\": true%' AND regime != 'Unclassified' ORDER BY run_at DESC", (account_id,)):
        if r[0] in ("HOLD / MAINTAIN", "WAIT FOR A SPECIFIC TRIGGER", "NO ACTION"):
            n += 1
        else:
            break
    return n


def settle_pending(store: Store, account_id: str, now: datetime, fallback_marks: dict | None = None) -> list:
    """Buys funded by a sale are placed once the sale has filled and the proceeds exist (the simulator never lends against unfilled sells)."""
    out = []
    for r in store.conn.execute("SELECT run_id, record_json FROM meridian_runs WHERE account_id=? ORDER BY run_at", (account_id,)).fetchall():
        rec = json.loads(r["record_json"])
        for a in rec["actions"]:
            if a.get("status") != "awaiting_proceeds":
                continue
            key = f"mer:{r['run_id']}:{a['instrument_id']}:BUY"
            if store.conn.execute("SELECT 1 FROM orders WHERE account_id=? AND client_key=?", (account_id, key)).fetchone():
                continue
            funding = store.conn.execute("SELECT order_id FROM orders WHERE account_id=? AND client_key=?",
                                         (account_id, f"mer:{r['run_id']}:{a['funded_by']}:SELL")).fetchone()
            if funding is None:
                continue
            st = current_state(store, funding[0])
            if st in (OrderState.REJECTED, OrderState.EXPIRED, OrderState.CANCELED):
                out.append({"run": r["run_id"], "instrument": a["instrument_id"], "result": f"funding sale {st.value}; buy not placed"})
                continue
            if st is not OrderState.FILLED:
                continue
            bars = bars_known_at(store, a["instrument_id"], now)
            if not bars:
                continue
            state = state_from_entries(store, account_id, now)
            px = Decimal(str(bars[-1].close))
            usd = min(Decimal(str(a["usd"])), state.cash * Decimal("0.99"))
            qty = (usd / px).quantize(Decimal("1"), rounding=ROUND_DOWN)
            marks = {i: Decimal(str(bars_known_at(store, i, now)[-1].close)) for i in state.positions if bars_known_at(store, i, now)}
            for i in state.positions:
                if i not in marks and fallback_marks and i in fallback_marks:
                    marks[i] = Decimal(str(fallback_marks[i]))
            if all(i in marks for i in state.positions):         # never let late-settled buys push a name past the position limit
                nav = state.cash + sum((q * marks[i] for i, q in state.positions.items()), ZERO)
                room = Decimal(str(position_limit(store))) * nav - state.positions.get(a["instrument_id"], ZERO) * px
                qty = min(qty, (room / px).quantize(Decimal("1"), rounding=ROUND_DOWN)) if room > 0 else ZERO
            if qty < 1 or qty * px < MIN_TRADE_USD:
                out.append({"run": r["run_id"], "instrument": a["instrument_id"], "result": "proceeds too small or position limit reached"})
                continue
            oid = propose_order(store, OrderRequest(account_id, a["instrument_id"], "BUY", str(qty), AGENT, SCORING_VERSION,
                                                    f"{a['rationale']} (funded by sale of {_sym(a['funded_by'])}, run {r['run_id']})", client_key=key), _stamp(store, now), fallback_marks)
            out.append({"run": r["run_id"], "instrument": a["instrument_id"], "result": current_state(store, oid).value})
    return out


def pending_effects(store: Store, account_id: str) -> tuple[dict, Decimal]:
    """Orders already decided but not yet filled (open simulator orders, and buys still awaiting sale proceeds).
    A run must see them, or it would decide the same trade again every day until the fill arrives."""
    qty: dict[str, Decimal] = {}
    notional = ZERO
    for o in store.conn.execute("SELECT order_id, instrument_id, side, quantity FROM orders WHERE account_id=?", (account_id,)).fetchall():
        if current_state(store, o["order_id"]) in (OrderState.ACCEPTED_BY_SIMULATOR, OrderState.PARTIALLY_FILLED):
            q = Decimal(o["quantity"])
            qty[o["instrument_id"]] = qty.get(o["instrument_id"], ZERO) + (q if o["side"] == "BUY" else -q)
            if o["side"] == "BUY":
                notional += q            # priced by the caller at the last close
    awaiting: dict[str, Decimal] = {}
    for r in store.conn.execute("SELECT run_id, record_json FROM meridian_runs WHERE account_id=?", (account_id,)).fetchall():
        for a in json.loads(r["record_json"])["actions"]:
            if a.get("status") == "awaiting_proceeds" and not store.conn.execute(
                    "SELECT 1 FROM orders WHERE account_id=? AND client_key=?", (account_id, f"mer:{r['run_id']}:{a['instrument_id']}:BUY")).fetchone():
                funding = store.conn.execute("SELECT order_id FROM orders WHERE account_id=? AND client_key=?", (account_id, f"mer:{r['run_id']}:{a['funded_by']}:SELL")).fetchone()
                if funding and current_state(store, funding[0]) not in (OrderState.REJECTED, OrderState.EXPIRED, OrderState.CANCELED):
                    awaiting[a["instrument_id"]] = awaiting.get(a["instrument_id"], ZERO) + Decimal(a["quantity"])
    for i, q in awaiting.items():
        qty[i] = qty.get(i, ZERO) + q
    return qty, notional


def _execute(store: Store, record: dict, now: datetime, fallback_marks) -> list:
    placed = []
    for a in sorted(record["actions"], key=lambda x: 0 if x["side"] == "SELL" else 1):
        if a.get("status") == "awaiting_proceeds":
            continue
        key = f"mer:{record['run_id']}:{a['instrument_id']}:{a['side']}"
        try:
            oid = propose_order(store, OrderRequest(record["account_id"], a["instrument_id"], a["side"], a["quantity"], AGENT, SCORING_VERSION,
                                                    a["rationale"], client_key=key), _stamp(store, now), fallback_marks)
            state = current_state(store, oid).value
        except StaleOrInvalidDataError as exc:                      # hard veto: critical data invalid; retried on the next run of the day
            state = f"BLOCKED_BY_DATA_GATE ({exc})"
        placed.append({"instrument_id": a["instrument_id"], "side": a["side"], "quantity": a["quantity"], "client_key": key, "state": state})
    return placed


def run_cycle(store: Store, account_id: str, now: datetime, symbols: list[str], *, basis_total: dict | None = None,
              protected: frozenset | set | None = None, benchmark: str = "SPY", max_actions: int = 3, fallback_marks: dict | None = None,
              label: str = "portfolio decision") -> dict:
    acct = store.conn.execute("SELECT kind FROM ledger_accounts WHERE account_id=?", (account_id,)).fetchone()
    if acct is None:
        raise NexusError("unknown account")
    kind = LedgerKind(acct["kind"])
    if kind is LedgerKind.ACTUAL:
        raise NexusError("MERIDIAN manages shadow and paper portfolios only; the ACTUAL ledger is never ordered against")
    now = _stamp(store, now)                                  # ledger entries made moments ago (e.g. a freshly opened shadow) must be visible
    day = f"run-{account_id}-{now.date().isoformat()}"
    today = store.conn.execute("SELECT run_id, record_json FROM meridian_runs WHERE run_id=? OR run_id LIKE ? ORDER BY run_at", (day, day + "-r%")).fetchall()
    prior = today[-1] if today and not _blocked(json.loads(today[-1]["record_json"])) else None
    run_id = prior["run_id"] if prior else (day if not today else f"{day}-r{len(today) + 1}")     # a data-blocked run is superseded by the next attempt
    settled = settle_pending(store, account_id, now, fallback_marks)
    if prior:                                                    # idempotent: finish any unplaced orders, return the stored record
        rec = json.loads(prior["record_json"])
        return {**rec, "execution": _execute(store, rec, now, fallback_marks), "settled": settled, "reused": True}
    protected = frozenset(protected or ())
    basis_total = basis_total or {}
    real_state = state_from_entries(store, account_id, now)
    pend, _ = pending_effects(store, account_id)
    from ..accounting import AccountState
    pos = dict(real_state.positions)
    for i, q in pend.items():
        pos[i] = pos.get(i, ZERO) + q
    pos = {i: q for i, q in pos.items() if q > 0}
    cash_eff = real_state.cash
    for o in store.conn.execute("SELECT order_id, instrument_id, quantity FROM orders WHERE account_id=? AND side='BUY'", (account_id,)).fetchall():
        if current_state(store, o["order_id"]) in (OrderState.ACCEPTED_BY_SIMULATOR, OrderState.PARTIALLY_FILLED):
            b = bars_known_at(store, o["instrument_id"], now)
            if b:
                cash_eff -= Decimal(o["quantity"]) * Decimal(str(b[-1].close))
    state = AccountState(account_id, cash_eff, pos)
    ids = sorted({iid(s) for s in symbols} | set(state.positions))
    bars = {i: bars_known_at(store, i, now) for i in ids}
    gate = DecisionDataGate(store)
    fresh = {i for i in ids if bars[i] and gate.check(i, now).ok}
    stale = sorted(i for i in ids if bars[i] and i not in fresh)          # hard veto: critical pricing data invalid for these
    feats = {i: F.compute(b) for i, b in bars.items() if i in fresh}
    feats = {i: f for i, f in feats.items() if f is not None}
    gaps = sorted(i for i in ids if i not in feats)
    marks = {i: Decimal(str(bars[i][-1].close)) for i in state.positions if bars.get(i)}
    base_pending = {i: q for i, q in pend.items()}
    for i in state.positions:
        if i not in marks and fallback_marks and i in fallback_marks:
            marks[i] = Decimal(str(fallback_marks[i]))
    bench = feats.get(iid(benchmark))
    base = {"run_id": run_id, "account_id": account_id, "account_kind": kind.value, "label": label, "scoring_version": SCORING_VERSION,
            "data_gaps": gaps, "stale_data": stale, "decided_at": to_iso(_stamp(store, now))}
    unpriced = [i for i in state.positions if i not in marks]
    if bench is None or unpriced or not feats or (state.cash + sum((q * marks[i] for i, q in state.positions.items()), ZERO)) <= 0:
        if bench is None:
            why = "benchmark price data is stale or unavailable, so the regime cannot be classified"
        elif unpriced:
            why = f"held instruments without a valid price ({', '.join(_sym(i) for i in unpriced)}): NAV is unpriceable"
        elif not feats:
            why = "no instrument has enough fresh history"
        else:
            why = "the portfolio has no positive value to manage"
        return _finish(store, {**base, "regime": "Unclassified", "hurdle": {"final": 0.0, "explanation": "not computed"}, "decision_type": "NO ACTION",
                               "headline": f"NO ACTION: {why}. Hard veto: critical pricing data invalid or missing.",
                               "blocked_by_data": True, "actions": [], "no_trade": {"reason": why, "actionable_when": "valid benchmark and holding prices are ingested"}},
                       [], now, settled, fallback_marks)
    nav = state.cash + sum((q * marks[i] for i, q in state.positions.items()), ZERO)
    navf = float(nav)
    weights = {i: float(q * marks[i]) / navf for i, q in state.positions.items()}
    breadth = sum(1 for f in feats.values() if f["trend200"] > 0) / len(feats)
    regime, regime_why = classify_regime(bench, breadth)
    sim = load_sim_config()
    cost_bps = float(sim["slippage_bps"]) + float(sim["half_spread_bps"])
    rets = {i: F.daily_returns(bars[i]) for i in feats}
    port: dict[str, float] = {}
    for i, w in weights.items():
        for d, r in rets.get(i, {}).items():
            port[d] = port.get(d, 0.0) + w * r
    gain = {}
    for i, q in state.positions.items():
        b = basis_total.get(i)
        gain[i] = None if (b is None or q == 0) else float(marks[i] / (Decimal(str(b)) / q) - 1)
    ctx = Ctx(regime, bench, breadth, feats, rets, port, weights, navf, 0.05 * navf, set(state.positions), protected, gain, cost_bps)
    scores, views = {}, {}
    for i in feats:
        scores[i], views[i] = evaluate(ctx, i)
    held = {i: scores[i] for i in state.positions if i in scores}
    opps = {i: s for i, s in scores.items() if i not in state.positions}
    base_h = REGIME_HURDLES[regime]
    top = sorted(scores, key=lambda i: -scores[i].value)[:5]
    disp = sum(disagreement(views[i]) for i in top) / len(top)
    cash_w = float(state.cash) / navf
    hurdle = compute_hurdle(regime, bench["dd252"], sum(1 for s in scores.values() if s.value >= base_h), cash_w, disp, _prior_no_trade_streak(store, account_id), breadth)
    cs = cash_score(regime)
    cap = position_limit(store)
    actions: list[dict] = []
    sells: dict[str, dict] = {}
    # ---- sells / reductions: a holding is sold when it scores below reserve cash even after the cost of getting out
    for i, q in state.positions.items():
        if i in protected or i not in scores:
            continue
        if i not in real_state.positions or q > real_state.positions[i]:
            continue                                         # nothing real to sell yet (the position is only a pending buy)
        px = marks[i]
        bps = basis_total.get(i)
        src = holding_source(i, scores[i].value, q, px, None if bps is None else Decimal(str(bps)) / q, cost_bps)
        if scores[i].value + src.friction_pts < cs and len(sells) < max_actions:
            sells[i] = {"instrument_id": i, "side": "SELL", "quantity": str(q), "usd": float(q * px), "type": "SELL / REDUCE",
                        "rationale": (f"{_sym(i)} scores {scores[i].value:.1f}, below reserve cash {cs:.1f} even after {src.friction_pts:.1f} points of exit friction and tax; "
                                      f"drivers: {', '.join(scores[i].drivers)}"),
                        "funding_source": src.to_dict(), "invalidation": "n/a (exit)", "review": "re-score next run"}
        elif weights[i] > TRIM_BAND and len(sells) < max_actions:
            target_usd = Decimal(str(cap)) * nav
            qty = ((q * px - target_usd) / px).quantize(Decimal("1"), rounding=ROUND_UP)
            if 0 < qty <= q:
                sells[i] = {"instrument_id": i, "side": "SELL", "quantity": str(qty), "usd": float(qty * px), "type": "REBALANCE",
                            "rationale": f"{_sym(i)} is {weights[i]:.1%} of the portfolio, above the {cap:.0%} position limit plus band: trim back toward the limit",
                            "funding_source": src.to_dict(), "invalidation": "n/a", "review": "next run"}
    # ---- buys / adds: opportunities and held names with room, best score first, each against its exact funding source
    cash_avail = float(state.cash) - CASH_FLOOR * navf + sum(s["usd"] for s in sells.values()) * 0.995
    cash_free = float(state.cash) - CASH_FLOOR * navf
    candidates = [i for i in scores if (i not in state.positions or (weights.get(i, 0.0) < cap * 0.7 and i not in sells))]
    ranked = sorted(candidates, key=lambda i: -scores[i].value)
    buys, used_src = [], set()
    holdings_src = {i: holding_source(i, scores[i].value, q, marks[i], None if basis_total.get(i) is None else Decimal(str(basis_total[i])) / q, cost_bps)
                    for i, q in state.positions.items() if i in scores and i not in protected}
    for j, sl in sells.items():                                    # a planned sale can fund a buy once it fills; only that sale's proceeds are available
        if j in holdings_src:
            holdings_src[j].available_usd = sl["usd"]
    best_fail = None
    for i in ranked:
        s = scores[i]
        if len([a for a in buys]) >= max_actions:
            break
        if s.value < hurdle.final:
            best_fail = best_fail or (i, "score below the action hurdle")
            break
        w_t = _size(s.value, hurdle.final, feats[i]["vol60"], s.confidence, cap)
        usd = max(0.0, (w_t - weights.get(i, 0.0)) * navf)
        if usd < float(MIN_TRADE_USD):
            best_fail = best_fail or (i, f"already at or near its target weight ({weights.get(i, 0.0):.1%} vs {w_t:.1%})")
            continue
        buy_frac = cost_bps / 10_000
        options = []
        if cash_free >= min(usd, 0.5 * usd + 1):
            options.append((edge(s.value, buy_frac, Source("CASH", "cash", cs, cash_free)), Source("CASH", "reserve cash", cs, cash_free), min(usd, cash_free)))
        for j, src in holdings_src.items():
            if j in used_src or j == i:
                continue
            options.append((edge(s.value, buy_frac, src), src, min(usd, src.available_usd)))
        if not options:
            best_fail = best_fail or (i, "no funding source available (no free cash and no sellable holding)")
            continue
        full = [o for o in options if o[2] >= 0.8 * usd]            # prefer a source that can fund the whole position over a better-scoring sliver
        e, src, amt = max(full or options, key=lambda t: t[0])
        if e < MIN_EDGE:
            best_fail = best_fail or (i, f"edge over its best funding source ({src.subject}) is {e:+.1f} points, below the {MIN_EDGE:.1f} minimum")
            continue
        px = marks.get(i) or Decimal(str(bars[i][-1].close))
        q = (Decimal(str(amt)) / px).quantize(Decimal("1"), rounding=ROUND_DOWN)
        if q < 1 or q * px < MIN_TRADE_USD:
            continue
        act = {"instrument_id": i, "side": "BUY", "quantity": str(q), "usd": float(q * px), "type": "BUY / ADD" if i in state.positions else "BUY / ADD",
               "score": round(s.value, 2), "edge": round(e, 2), "target_weight": round(w_t, 4),
               "post_trade_weight": round((weights.get(i, 0.0) * navf + float(q * px)) / navf, 4),
               "entry": "market order at the next session open (simulated fill with slippage and half-spread)",
               "funding_source": src.to_dict(),
               "estimated_costs_usd": round(float(q * px) * buy_frac + src.cost_usd * (float(q * px) / max(src.available_usd, 1)) if src.kind == "HOLDING" else float(q * px) * buy_frac, 2),
               "estimated_tax_usd": round(src.tax_usd * min(1.0, float(q * px) / max(src.available_usd, 1)), 2) if src.kind == "HOLDING" else 0.0,
               "rationale": f"{_sym(i)} scores {s.value:.1f} (hurdle {hurdle.final:.1f}), {e:+.1f} points ahead of {src.subject if src.kind=='HOLDING' else 'reserve cash'} after friction and tax; "
                            f"drivers: {', '.join(s.drivers)}",
               "invalidation": f"close below the 200-day average (${feats[i]['sma200']:.2f}) or score falling under reserve cash",
               "horizon": "6-12 months, reviewed every run", "review": "re-scored every run; exits when it scores below reserve cash"}
        if src.kind == "CASH":
            cash_free -= float(q * px)
        elif src.subject in sells:
            used_src.add(src.subject)
            act["status"] = "awaiting_proceeds"
            act["funded_by"] = src.subject
            act["type"] = "ROTATE"
            sells[src.subject]["type"] = "ROTATE"
        else:
            used_src.add(src.subject)
            need = float(q * px)
            sq = min(state.positions[src.subject], (Decimal(str(need * 1.01)) / marks[src.subject]).quantize(Decimal("1"), rounding=ROUND_UP))
            sells[src.subject] = {"instrument_id": src.subject, "side": "SELL", "quantity": str(sq), "usd": float(sq * marks[src.subject]), "type": "ROTATE",
                                  "rationale": f"sold to fund {_sym(i)} (edge {e:+.1f}); {_sym(src.subject)} scores {src.score:.1f}", "funding_source": src.to_dict(),
                                  "invalidation": "n/a", "review": "next run"}
            act["status"] = "awaiting_proceeds"
            act["funded_by"] = src.subject
            act["type"] = "ROTATE"
        buys.append(act)
    actions = list(sells.values()) + buys
    types = {a["type"] for a in actions}
    top_i = ranked[0] if ranked else None
    no_trade = None
    if not actions:
        if best_fail is None and top_i is not None:
            best_fail = (top_i, "score below the action hurdle")
        bi, why = best_fail if best_fail else (None, "no candidate")
        if bi is not None:
            s = scores[bi]
            gap = hurdle.final - s.value
            trig = (f"{_sym(bi)} needs +{gap:.1f} score points: a pullback toward its 50-day average (${feats[bi]['sma50']:.2f}) with trend intact, or improved momentum/liquidity, "
                    f"or a lower regime hurdle" if gap > 0 else "a funding source that is worth at least a minimum edge less than it, or a larger funding pool")
            no_trade = {"best_candidate": _sym(bi), "score": round(s.value, 2), "funding_source_score": round(cs, 2), "hurdle": round(hurdle.final, 2),
                        "reason": why, "actionable_when": trig, "gap_to_hurdle": round(gap, 2)}
        if no_trade and no_trade["gap_to_hurdle"] <= 1.0 and no_trade["gap_to_hurdle"] > 0:
            dtype = "WAIT FOR A SPECIFIC TRIGGER"
            head = f"WAIT: {no_trade['best_candidate']} {no_trade['score']} vs hurdle {no_trade['hurdle']}; trigger: {no_trade['actionable_when']}"
        elif state.positions:
            dtype = "HOLD / MAINTAIN"
            head = (f"HOLD / MAINTAIN: every holding scores above reserve cash ({cs:.1f}); best alternative {no_trade['best_candidate'] if no_trade else 'none'} "
                    f"({no_trade['score'] if no_trade else 'n/a'}) did not clear hurdle {hurdle.final:.1f} with minimum edge: {why}")
        else:
            dtype = "NO ACTION"
            head = f"NO ACTION: nothing clears the hurdle ({hurdle.final:.1f}); best candidate {no_trade['best_candidate'] if no_trade else 'none'}: {why}"
    else:
        dtype = ("ROTATE" if "ROTATE" in types else "REBALANCE" if types == {"REBALANCE"} else
                 "SELL / REDUCE" if all(a["side"] == "SELL" for a in actions) else "BUY / ADD")
        head = f"{dtype}: " + "; ".join(f"{a['side']} {a['quantity']} {_sym(a['instrument_id'])}" for a in actions)
    evid = {i: [v.to_dict() for v in views[i]] for i in set(top) | {a["instrument_id"] for a in actions}}
    leaderboard = [{"rank": n + 1, "subject": _sym(i), "score": round(scores[i].value, 2), "gap_to_hurdle": round(hurdle.final - scores[i].value, 2),
                    "held": i in state.positions} for n, i in enumerate(sorted(scores, key=lambda x: -scores[x].value)[:15])]
    record = {**base, "regime": regime, "regime_basis": regime_why, "hurdle": hurdle.to_dict(), "reserve_cash_score": round(cs, 2),
              "nav": round(navf, 2), "cash_weight": round(cash_w, 4), "decision_type": dtype, "headline": head, "actions": actions, "no_trade": no_trade,
              "leaderboard": leaderboard, "agent_views": evid, "agent_disagreement": round(disp, 3),
              "uncertainty": ["scores use price-derived proxies for valuation, durability and catalysts (no fundamentals or news feed)",
                              "tax rate and gains are assumptions where basis or lots are unknown", "simulated fills use conservative placeholder costs"],
              "expected_terminal_wealth_note": "not estimated: no calibrated return distribution exists yet (planned: learning loop)"}
    return _finish(store, record, [(i, "HOLDING" if i in state.positions else "OPPORTUNITY", scores[i]) for i in scores], now, settled, fallback_marks, cs)


def _finish(store: Store, record: dict, scored: list, now: datetime, settled: list, fallback_marks, cs: float | None = None) -> dict:
    at = _stamp(store, now)
    record["decided_at"] = to_iso(at)
    sha = _sha(record)
    ev = store.events.append(EventType.DECISION_RECORDED, "meridian", AGENT,
                             {"run_id": record["run_id"], "account_id": record["account_id"], "decision_type": record["decision_type"],
                              "record_sha256": sha, "regime": record["regime"], "hurdle": record["hurdle"].get("final")}, occurred_at=at)
    store.conn.execute("BEGIN IMMEDIATE")
    try:
        store.conn.execute("INSERT INTO meridian_runs VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (record["run_id"], record["account_id"], to_iso(at), record["regime"], float(record["hurdle"].get("final", 0.0)),
                            record["decision_type"], record["label"], json.dumps(record, sort_keys=True, default=str), sha, ev.event_id))
        for i, kind, s in scored:
            store.conn.execute("INSERT INTO meridian_scores VALUES (?,?,?,?,?,?,?)",
                               (record["run_id"], i, kind, s.value, s.confidence, None, json.dumps(s.to_dict(), sort_keys=True)))
        if cs is not None:
            store.conn.execute("INSERT INTO meridian_scores VALUES (?,?,?,?,?,?,?)",
                               (record["run_id"], "CASH", "RESERVE_CASH", cs, 0.5, None, json.dumps({"basis": "reserve capital: short-rate yield plus regime option value"})))
        store.conn.execute("COMMIT")
    except Exception:
        if store.conn.in_transaction:
            store.conn.execute("ROLLBACK")
        raise
    return {**record, "execution": _execute(store, record, now, fallback_marks), "settled": settled, "reused": False}
