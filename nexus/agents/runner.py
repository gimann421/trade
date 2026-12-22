"""Operational entry point: one full MERIDIAN cycle on the MERIDIAN paper sleeve, then the paralysis audit and a compact summary."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from ..accounting import record_entry
from ..domain.enums import LedgerKind
from ..ideas import UNIVERSE
from ..store import Store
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
