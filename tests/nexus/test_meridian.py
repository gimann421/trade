import json
import math
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from nexus import sleeve
from nexus.accounting import record_entry, state_from_entries
from nexus.adapters.fixture import FixtureAdapter
from nexus.agents import funding, hurdles, journal, meridian
from nexus.agents.scoring import WEIGHTS
from nexus.calendars import NyseCalendar
from nexus.domain import AssetClass, Bar, CapabilityTier, Instrument, LedgerKind
from nexus.errors import NexusError
from nexus.ideas import iid
from nexus.ingestion import ingest_daily_bars
from nexus.orders import current_state

SESS = NyseCalendar().sessions_between(date(2025, 9, 1), date(2026, 11, 13))


def series(sym, drift, amp=0.004, n=None):
    out, c = [], 100.0
    for k, d in enumerate(SESS[:n]):
        c *= 1 + drift + amp * math.sin(k / 3.0)
        out.append(Bar(iid(sym), d.isoformat(), c, c * 1.01, c * 0.99, c, 8_000_000))
    return out


def world(store, clock, spec):
    for s in spec:
        store.register_instrument(Instrument(iid(s), {"alpaca": s}, AssetClass.EQUITY, "USD", "America/New_York", capability_tier=CapabilityTier.R3))
    end = SESS[-1]
    clock.now = datetime.combine(end, datetime.min.time().replace(hour=22), tzinfo=timezone.utc)
    ad = FixtureAdapter([b for s, d in spec.items() for b in series(s, d)], clock=clock)
    for s in spec:
        ingest_daily_bars(store, ad, iid(s), SESS[0], end)
    return clock.now


STRONG = {"SPY": 0.0007, "AA": 0.0030, "BB": 0.0025, "CC": 0.0020, "DD": -0.0030}


def test_hurdle_table_matches_v21_and_adjustments_are_capped():
    assert hurdles.REGIME_HURDLES == {"Panic": 7.4, "Crisis": 7.6, "Risk-Off": 8.0, "Cautious/Transitional": 8.3, "Normal": 8.5,
                                     "Constructive": 8.7, "Risk-On": 9.0, "Euphoric/Crowded": 9.3}
    h = hurdles.compute_hurdle("Normal", -0.25, 0, 0.30, 0.0, 9, 0.5)          # three downward adjustments (-0.9) must be capped
    assert abs(h.final - h.base) <= hurdles.MAX_TOTAL_ADJUSTMENT + 1e-9 and "capped" in h.explanation and h.adjustments
    assert abs(sum(WEIGHTS.values()) - 1) < 1e-9


def test_funding_compares_exact_source_after_tax_and_friction():
    q, px = Decimal(100), Decimal(50)
    gain = funding.holding_source("EQ:US:X", 6.0, q, px, Decimal(20), 7)          # big embedded gain -> tax -> friction points
    flat = funding.holding_source("EQ:US:X", 6.0, q, px, Decimal(50), 7)
    assert gain.tax_usd > 0 and flat.tax_usd == 0 and gain.friction_pts > flat.friction_pts
    assert funding.edge(9.0, 0.0007, flat) > funding.edge(9.0, 0.0007, gain)


def test_meridian_buys_strong_names_from_cash_and_records_everything(store, clock):
    now = world(store, clock, STRONG)
    acct = sleeve.ensure_sleeve(store, now)
    out = meridian.run_cycle(store, acct, now, list(STRONG))
    assert out["decision_type"] == "BUY / ADD" and out["actions"], out["headline"]
    assert all(a["funding_source"]["kind"] == "CASH" and a["side"] == "BUY" for a in out["actions"])
    assert out["hurdle"]["explanation"] and out["regime"] in hurdles.REGIME_HURDLES
    a = out["actions"][0]
    for k in ("instrument_id", "quantity", "entry", "post_trade_weight", "estimated_costs_usd", "estimated_tax_usd", "invalidation", "horizon", "review", "rationale"):
        assert k in a
    assert out["agent_views"] and set(next(iter(out["agent_views"].values()))[0]) >= {"vote", "confidence", "evidence", "counterargument", "uncertainty", "would_change_view"}
    assert all(e["state"] == "ACCEPTED_BY_SIMULATOR" for e in out["execution"])
    assert all(a["post_trade_weight"] <= meridian.position_limit(store) + 1e-6 for a in out["actions"])
    # the decision is on the audit chain before any outcome, the run row is immutable, scores are stored
    assert store.conn.execute("SELECT COUNT(*) FROM meridian_scores WHERE run_id=?", (out["run_id"],)).fetchone()[0] >= len(STRONG)
    with pytest.raises(Exception):
        store.conn.execute("UPDATE meridian_runs SET decision_type='X'")
    again = meridian.run_cycle(store, acct, now, list(STRONG))                      # idempotent per day
    assert again["reused"] and len(again["execution"]) == len(out["execution"])
    assert store.conn.execute("SELECT COUNT(*) FROM orders WHERE account_id=?", (acct,)).fetchone()[0] == len(out["actions"])
    assert journal.journal(store, acct)[0]["decision"] == "BUY / ADD" and journal.leaderboard(store, acct)["rows"]


def test_weak_holding_is_sold_but_protected_index_fund_is_never_sold(store, clock):
    now = world(store, clock, {**STRONG, "VTI": -0.0030})
    sh = store.create_account(LedgerKind.SHADOW, "s").account_id
    record_entry(store, sh, "DEPOSIT", now, cash_delta="20000")
    record_entry(store, sh, "ADJUSTMENT", now, instrument_id=iid("DD"), qty_delta="100", note="opening")
    record_entry(store, sh, "ADJUSTMENT", now, instrument_id=iid("VTI"), qty_delta="100", note="opening")
    out = meridian.run_cycle(store, sh, now, list(STRONG) + ["VTI"], protected={iid("VTI")})
    sold = {a["instrument_id"] for a in out["actions"] if a["side"] == "SELL"}
    assert iid("DD") in sold and iid("VTI") not in sold
    assert any("below reserve cash" in a["rationale"] for a in out["actions"] if a["side"] == "SELL")


def test_no_trade_run_still_ends_in_an_explicit_decision_with_trigger(store, clock):
    flat = {"SPY": 0.0, "AA": 0.0002, "BB": -0.0005}
    now = world(store, clock, flat)
    acct = sleeve.ensure_sleeve(store, now)
    out = meridian.run_cycle(store, acct, now, list(flat))
    assert out["decision_type"] in ("WAIT FOR A SPECIFIC TRIGGER", "NO ACTION", "HOLD / MAINTAIN") and not out["actions"]
    nt = out["no_trade"]
    assert nt and {"best_candidate", "score", "funding_source_score", "hurdle", "reason", "actionable_when"} <= set(nt)
    assert store.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_actual_ledger_is_refused_and_missing_benchmark_is_an_explicit_no_action(store, clock):
    now = world(store, clock, {"AA": 0.002})
    actual = store.create_account(LedgerKind.ACTUAL, "real").account_id
    with pytest.raises(NexusError):
        meridian.run_cycle(store, actual, now, ["AA"])
    acct = sleeve.ensure_sleeve(store, now)
    out = meridian.run_cycle(store, acct, now, ["AA"])                                  # no SPY bars
    assert out["decision_type"] == "NO ACTION" and "benchmark" in out["headline"]


def test_paralysis_audit_reports_but_never_forces_a_trade(store, clock):
    flat = {"SPY": 0.0, "AA": 0.0002, "BB": -0.0005}
    now = world(store, clock, flat)
    acct = sleeve.ensure_sleeve(store, now)
    for k in range(3):                                                                    # three consecutive days without a trade (later days would be data-blocked)
        t = now + timedelta(days=k)
        clock.now = t
        meridian.run_cycle(store, acct, t, list(flat))
    audit = journal.paralysis_audit(store, acct, clock.now, streak_trigger=3)
    assert audit["no_trade_streak"] >= 3 and audit["findings"]
    assert store.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_runner_creates_paper_sleeve_and_summarises(store, clock):
    from nexus.agents import runner
    now = world(store, clock, STRONG)
    import nexus.agents.runner as r
    r.UNIVERSE = list(STRONG)
    out = r.run_paper(store, now)
    assert out["decision_type"] == "BUY / ADD" and out["actions"] and "paralysis_audit" in out
    assert store.list_accounts(LedgerKind.PAPER_SLEEVE)[0].name == runner.PAPER_NAME


def test_data_blocked_run_is_superseded_by_the_next_attempt_and_not_counted_as_inaction(store, clock):
    now = world(store, clock, {"AA": 0.002})                                  # no SPY: blocked
    acct = sleeve.ensure_sleeve(store, now)
    first = meridian.run_cycle(store, acct, now, ["AA"])
    assert first["blocked_by_data"] and first["decision_type"] == "NO ACTION"
    # the benchmark arrives later the same day: a new run is allowed and acts
    ad = FixtureAdapter(series("SPY", 0.0007) + series("AA", 0.003) + series("BB", 0.0025), clock=clock)
    for s in ("SPY", "BB"):
        store.register_instrument(Instrument(iid(s), {"alpaca": s}, AssetClass.EQUITY, "USD", "America/New_York", capability_tier=CapabilityTier.R3))
    for s in ("SPY", "BB", "AA"):
        ingest_daily_bars(store, ad, iid(s), SESS[0], SESS[-1])
    clock.advance(minutes=5)
    second = meridian.run_cycle(store, acct, clock.now, ["SPY", "AA", "BB"])
    assert second["run_id"].endswith("-r2") and not second.get("blocked_by_data") and second["actions"]
    assert journal.paralysis_audit(store, acct, clock.now)["no_trade_streak"] == 0


def _snapshot(tmp_path, clock, cash, holdings):
    p = tmp_path / "snap.json"
    p.write_text(json.dumps({"as_of": clock.now.isoformat(), "source": "test statement", "confirmed_by": "owner", "cash": {"USD": cash},
                             "holdings": holdings, "estimated_fields": []}))
    return str(p)


def test_shadow_never_sells_or_funds_from_the_owners_index_funds(store, clock, tmp_path):
    import nexus.agents.runner as r
    spec = {**STRONG, "VTI": -0.0030, "VXUS": -0.0030, "RSP": -0.0030}      # all three index funds look terrible
    now = world(store, clock, spec)
    r.UNIVERSE = list(STRONG)
    snap = _snapshot(tmp_path, clock, "100", {"VTI": {"quantity": "200", "cost_basis": "20000"}, "VXUS": {"quantity": "200", "cost_basis": "20000"},
                                              "RSP": {"quantity": "100", "cost_basis": "10000"}, "DD": {"quantity": "300", "cost_basis": "10000"}})
    out = r.run_shadow(store, now, snap)
    sells = {a["instrument_id"] for a in out["actions"] if a["side"] == "SELL"}
    assert iid("DD") in sells and not ({iid("VTI"), iid("VXUS"), iid("RSP")} & sells)
    funded = {a.get("funded_by") for a in out["actions"] if a.get("funded_by")}
    assert funded <= {iid("DD")}
    assert out["actions"] and all(a["instrument_id"] not in (iid("VTI"), iid("VXUS"), iid("RSP")) for a in out["actions"])
    # the real-account ledger only ever received the snapshot; orders target the shadow ledger
    kinds = {store.conn.execute("SELECT kind FROM ledger_accounts WHERE account_id=?", (o[0],)).fetchone()[0] for o in store.conn.execute("SELECT DISTINCT account_id FROM orders")}
    assert kinds == {"SHADOW"}
    again = r.run_shadow(store, now, snap)                                   # idempotent: same shadow, same day
    assert again["reused"] and len(store.list_accounts(LedgerKind.SHADOW)) == 1


def test_learning_loop_reports_insufficient_data_and_never_scores_unknown_outcomes(store, clock):
    from nexus.agents import learning
    now = world(store, clock, STRONG)
    acct = sleeve.ensure_sleeve(store, now)
    meridian.run_cycle(store, acct, now, list(STRONG))
    rep = learning.calibration(store, now)
    assert rep["observations"] == 0 and "insufficient" in rep["status"] and not rep["proposals"]      # outcomes are not yet known
    assert learning.spearman(list(range(20)), list(range(20))) == pytest.approx(1.0)
    assert learning.spearman(list(range(20)), list(range(20, 0, -1))) == pytest.approx(-1.0)


def test_dashboard_shows_meridian_decisions(store, clock):
    from nexus.dashboard import render
    now = world(store, clock, STRONG)
    acct = sleeve.ensure_sleeve(store, now)
    meridian.run_cycle(store, acct, now, list(STRONG))
    html = render(store, [], now)
    assert "MERIDIAN decisions" in html and "Opportunity leaderboard" in html and "Decision journal" in html


def test_full_decision_cycle_decide_execute_hold_and_audit(store, clock):
    """Observe -> score -> decide -> paper-execute -> fills -> monitor next day -> journal, with accounting and the audit chain intact."""
    from nexus.accounting import verify_cash_identity
    for s in STRONG:
        store.register_instrument(Instrument(iid(s), {"alpaca": s}, AssetClass.EQUITY, "USD", "America/New_York", capability_tier=CapabilityTier.R3))
    day1, day2 = SESS[-4], SESS[-1]
    clock.now = datetime.combine(day1, datetime.min.time().replace(hour=22), tzinfo=timezone.utc)
    ad = FixtureAdapter([b for s, d in STRONG.items() for b in series(s, d)], clock=clock)
    for s in STRONG:
        ingest_daily_bars(store, ad, iid(s), SESS[0], day1)
    t1 = clock.now
    acct = sleeve.ensure_sleeve(store, t1)
    d1 = meridian.run_cycle(store, acct, t1, list(STRONG))
    assert d1["decision_type"] == "BUY / ADD" and state_from_entries(store, acct, t1).cash == Decimal("100000")      # nothing filled yet
    clock.now = datetime.combine(day2, datetime.min.time().replace(hour=22), tzinfo=timezone.utc)
    for s in STRONG:
        ingest_daily_bars(store, ad, iid(s), SESS[0], day2)
    t2 = clock.now
    assert sleeve.fill_pending(store, t2) == len(d1["actions"])                                                         # simulated fills at later opens
    st = state_from_entries(store, acct, t2)
    assert st.cash < Decimal("100000") and set(st.positions) == {a["instrument_id"] for a in d1["actions"]}
    d2 = meridian.run_cycle(store, acct, t2, list(STRONG))
    assert d2["run_id"] != d1["run_id"] and d2["nav"] > 0 and d2["decision_type"] in meridian.DECISIONS
    assert {r["subject"] for r in journal.leaderboard(store, acct)["rows"] if r["held"]}                                 # monitoring: holdings are scored
    verify_cash_identity(store, acct)
    assert store.events.verify_chain() > 0
    outs = journal.outcomes(store, acct, t2)
    assert len(outs) == len(d1["actions"]) + len(d2["actions"]) and all(o["since_decision"] is not None for o in outs)


def test_pending_orders_are_not_decided_twice(store, clock):
    now = world(store, clock, STRONG)
    sh = store.create_account(LedgerKind.SHADOW, "s").account_id
    record_entry(store, sh, "DEPOSIT", now, cash_delta="20000")
    record_entry(store, sh, "ADJUSTMENT", now, instrument_id=iid("DD"), qty_delta="100", note="opening")
    first = meridian.run_cycle(store, sh, now, list(STRONG))
    assert any(a["side"] == "SELL" and a["instrument_id"] == iid("DD") for a in first["actions"])
    clock.advance(days=1)
    second = meridian.run_cycle(store, sh, now + timedelta(days=1), list(STRONG))          # the sale has not filled yet
    assert not any(a["side"] == "SELL" and a["instrument_id"] == iid("DD") for a in second["actions"])
    n = store.conn.execute("SELECT COUNT(*) FROM orders WHERE account_id=? AND client_key LIKE '%DD:SELL'", (sh,)).fetchone()[0]
    assert n == 1
    buys = [a["instrument_id"] for a in first["actions"] if a["side"] == "BUY"]
    again = [a["instrument_id"] for a in second["actions"] if a["side"] == "BUY"]
    assert not set(buys) & set(again) or all(a["post_trade_weight"] <= meridian.position_limit(store) + 1e-6 for a in second["actions"])


def test_settled_buy_uses_fallback_marks_for_a_holding_without_bars(store, clock):
    """A rotation's buy is placed after the sale fills even when the portfolio holds a name the feed cannot price (explicit fallback mark)."""
    now = world(store, clock, {**STRONG})
    sh = store.create_account(LedgerKind.SHADOW, "s").account_id
    store.register_instrument(Instrument(iid("ZZ"), {"x": "ZZ"}, AssetClass.EQUITY, "USD", "America/New_York", capability_tier=CapabilityTier.R3))
    record_entry(store, sh, "DEPOSIT", now, cash_delta="500")
    record_entry(store, sh, "ADJUSTMENT", now, instrument_id=iid("ZZ"), qty_delta="10", note="unpriceable by feed")
    record_entry(store, sh, "ADJUSTMENT", now, instrument_id=iid("DD"), qty_delta="300", note="opening")
    fb = {iid("ZZ"): Decimal("20")}
    first = meridian.run_cycle(store, sh, now, list(STRONG), fallback_marks=fb)
    awaiting = [a for a in first["actions"] if a.get("status") == "awaiting_proceeds"]
    assert awaiting, first["headline"]
    sale = next(a for a in first["actions"] if a["side"] == "SELL")
    oid = store.conn.execute("SELECT order_id FROM orders WHERE account_id=? AND client_key LIKE ?", (sh, f"%{sale['instrument_id']}:SELL")).fetchone()[0]
    from nexus.domain.enums import OrderState
    from nexus.orders import transition
    t = clock.now + timedelta(days=1)
    clock.now = t
    px = Decimal(str(series("DD", STRONG["DD"])[-1].close))
    record_entry(store, sh, "TRADE", t, instrument_id=sale["instrument_id"], qty_delta="-" + sale["quantity"], price=str(px),
                 cash_delta=str(Decimal(sale["quantity"]) * px), ref=oid, note="test fill", actor="simulator")
    transition(store, oid, OrderState.FILLED, t, {"fill_qty": sale["quantity"]})
    out = meridian.settle_pending(store, sh, t, fb)
    assert out and out[0]["result"] == "ACCEPTED_BY_SIMULATOR", out                 # not REJECTED for an unpriceable NAV
