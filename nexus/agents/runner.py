"""Operational entry point: one full MERIDIAN cycle on the MERIDIAN paper sleeve, then the paralysis audit and a compact summary."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from ..accounting import record_entry
from ..domain.enums import LedgerKind
from ..ideas import UNIVERSE, iid
from ..store import Store
from ..timeutil import to_iso
from . import journal, meridian

PAPER_NAME = "MERIDIAN paper"
PAPER_CAPITAL = "100000"


def ensure_paper(store: Store, now: datetime) -> str:
    for a in store.list_accounts(LedgerKind.PAPER_SLEEVE):
        if a.name == PAPER_NAME:
            return a.account_id
    acct = store.create_account(LedgerKind.PAPER_SLEEVE, PAPER_NAME, "meridian")
    record_entry(store, acct.account_id, "DEPOSIT", max(now, store._clock()), cash_delta=PAPER_CAPITAL, note="notional starting capital (simulated)")
    return acct.account_id


def summarize(out: dict) -> dict:
    keep = ("run_id", "decided_at", "regime", "decision_type", "headline", "no_trade", "reserve_cash_score", "nav", "cash_weight", "data_gaps", "stale_data", "reused")
    s = {k: out.get(k) for k in keep}
    s["hurdle"] = out["hurdle"].get("explanation") and {"final": out["hurdle"].get("final"), "why": out["hurdle"]["explanation"]}
    s["actions"] = [{k: a.get(k) for k in ("side", "instrument_id", "quantity", "usd", "score", "edge", "post_trade_weight", "status", "rationale")} for a in out["actions"]]
    s["leaderboard"] = out.get("leaderboard", [])[:8]
    s["execution"] = out.get("execution")
    s["settled"] = out.get("settled")
    return s


def run_paper(store: Store, now: datetime, fallback_marks: dict | None = None) -> dict:
    acct = ensure_paper(store, now)
    out = meridian.run_cycle(store, acct, now, UNIVERSE, fallback_marks={k: Decimal(str(v)) for k, v in (fallback_marks or {}).items()} or None)
    audit = journal.paralysis_audit(store, acct, max(now, store._clock()))
    return {**summarize(out), "paralysis_audit": {k: audit[k] for k in ("runs", "decisions_taken", "no_trade_streak", "findings") if k in audit}}


SHADOW_NAME = "MERIDIAN shadow"
ACTUAL_NAME = "Schwab (owner snapshots)"
FUNDS = {"VTI", "VXUS", "RSP", "XLU"}


def _sync_actual_and_shadow(store: Store, now: datetime, snap: dict) -> tuple[str, dict]:
    """Record the owner snapshot on the ACTUAL ledger (read-only record) and open the shadow copy once. Holdings stay in the private DB."""
    from datetime import datetime as _dt
    from ..accounting import create_shadow_from_snapshot, import_actual_snapshot
    from ..domain.models import AssetClass, CapabilityTier, Instrument
    holdings = {iid(s): v for s, v in snap["holdings"].items()}
    for i in holdings:
        if store.get_instrument(i) is None:
            sym = i.split(":")[-1]
            store.register_instrument(Instrument(i, {"alpaca": sym}, AssetClass.FUND if sym in FUNDS else AssetClass.EQUITY, "USD",
                                                 "America/New_York", capability_tier=CapabilityTier.R3))
    actual = next((a.account_id for a in store.list_accounts(LedgerKind.ACTUAL) if a.name == ACTUAL_NAME), None) \
        or store.create_account(LedgerKind.ACTUAL, ACTUAL_NAME, "owner-import").account_id
    as_of = _dt.fromisoformat(snap["as_of"])
    row = store.conn.execute("SELECT snapshot_id FROM portfolio_snapshots WHERE account_id=? AND as_of=?", (actual, to_iso(as_of))).fetchone()
    sid = row[0] if row else import_actual_snapshot(
        store, actual, as_of, snap["source"], snap["confirmed_by"], cash=snap["cash"],
        holdings={i: {"quantity": v["quantity"], "cost_basis": v.get("cost_basis")} for i, v in holdings.items()},
        estimated_fields=snap.get("estimated_fields", []))
    shadow = next((a.account_id for a in store.list_accounts(LedgerKind.SHADOW) if a.name == SHADOW_NAME), None)
    if shadow is None:
        shadow = create_shadow_from_snapshot(store, sid, SHADOW_NAME, max(now, store._clock()), "meridian")
    return shadow, holdings


def run_shadow(store: Store, now: datetime, snapshot_path: str, adapter=None, fallback_marks: dict | None = None) -> dict:
    """MERIDIAN manages a SHADOW copy of the owner's real portfolio. The owner's index funds (protected_from_sales) are never sold or
    used as a funding source. Nothing here places a real order; the owner places any trade himself."""
    import json
    from datetime import timedelta
    from ..calendars import NyseCalendar
    from ..ingestion import ingest_daily_bars
    snap = json.load(open(snapshot_path))
    shadow, holdings = _sync_actual_and_shadow(store, now, snap)
    if adapter is not None:
        end = NyseCalendar().last_completed_session(now, timedelta(minutes=60)) or now.date()
        for i in holdings:
            try:
                ingest_daily_bars(store, adapter, i, end - timedelta(days=520), end)
            except Exception:                              # e.g. KRKNF has no bars on the primary feed: it stays hold-only on a labelled mark
                pass
    lim = store.config.risk_limits.get("owner_limits", {})
    protected = {iid(s) for s in (lim.get("protected_from_sales") or [])}
    basis = {i: v["cost_basis"] for i, v in holdings.items() if v.get("cost_basis") is not None}
    syms = sorted({*UNIVERSE, *(i.split(":")[-1] for i in holdings)})
    out = meridian.run_cycle(store, shadow, now, syms, basis_total=basis, protected=protected,
                             fallback_marks={k: Decimal(str(v)) for k, v in (fallback_marks or {}).items()} or None)
    audit = journal.paralysis_audit(store, shadow, max(now, store._clock()))
    return {**summarize(out), "paralysis_audit": {k: audit[k] for k in ("runs", "decisions_taken", "no_trade_streak", "findings") if k in audit}}
