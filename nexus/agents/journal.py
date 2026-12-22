"""Decision journal, opportunity leaderboard, outcome scoring and the paralysis audit (v2.1 sections 4 and 6; spec section 12)."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime

from ..ingestion import bars_known_at
from ..timeutil import to_iso
from .hurdles import REGIME_HURDLES

LABELS = ("portfolio decision", "experimental strategy", "backtest candidate", "paper strategy", "live eligible")


def strategy_label(promotion_tier: str | None) -> str:
    """Label for a systematic strategy by its Q-tier. Nothing is ever 'live eligible' at launch (real execution is disabled)."""
    n = int(promotion_tier[1:]) if promotion_tier else 0
    return "experimental strategy" if n <= 1 else "backtest candidate" if n <= 4 else "paper strategy"


def journal(store, account_id: str, limit: int = 20) -> list[dict]:
    out = []
    for r in store.conn.execute("SELECT run_id, run_at, regime, hurdle, decision_type, label, record_json FROM meridian_runs WHERE account_id=? ORDER BY run_at DESC LIMIT ?",
                                (account_id, limit)):
        rec = json.loads(r["record_json"])
        out.append({"run_id": r["run_id"], "run_at": r["run_at"], "regime": r["regime"], "hurdle": round(r["hurdle"], 2),
                    "decision": r["decision_type"], "headline": rec["headline"], "label": r["label"],
                    "orders": [dict(o) for o in store.conn.execute("SELECT instrument_id, side, quantity, client_key FROM orders WHERE account_id=? AND client_key LIKE ?",
                                                                   (account_id, f"mer:{r['run_id']}:%"))]})
    return out


def leaderboard(store, account_id: str, top: int = 10) -> dict:
    r = store.conn.execute("SELECT run_id, record_json FROM meridian_runs WHERE account_id=? ORDER BY run_at DESC LIMIT 1", (account_id,)).fetchone()
    if r is None:
        return {"run_id": None, "rows": []}
    rec = json.loads(r["record_json"])
    return {"run_id": r["run_id"], "regime": rec["regime"], "hurdle": rec["hurdle"]["final"], "reserve_cash_score": rec.get("reserve_cash_score"),
            "rows": rec.get("leaderboard", [])[:top]}


def outcomes(store, account_id: str, now: datetime, benchmark: str = "EQ:US:VTI") -> list[dict]:
    """Return since each executed MERIDIAN order's decision, against the benchmark over the same dates (pre-registered entry = last close at decision)."""
    out = []
    for o in store.conn.execute("SELECT instrument_id, side, decision_ts, client_key FROM orders WHERE account_id=? AND client_key LIKE 'mer:%' ORDER BY decision_ts", (account_id,)):
        def ret(i):
            b = bars_known_at(store, i, now)
            then = [x for x in b if x.session_date <= o["decision_ts"][:10]]
            return None if not then or not b else b[-1].close / then[-1].close - 1
        r, bm = ret(o["instrument_id"]), ret(benchmark)
        out.append({"client_key": o["client_key"], "instrument_id": o["instrument_id"], "side": o["side"], "since_decision": r, "benchmark_since": bm,
                    "excess": None if r is None or bm is None else (r - bm) * (1 if o["side"] == "BUY" else -1)})
    return out


def paralysis_audit(store, account_id: str, now: datetime, window: int = 20, streak_trigger: int = 5) -> dict:
    """Track actionable opportunities versus decisions taken. Repeated no-trade outcomes trigger a diagnostic review.
    The audit only reports; it never forces a trade and never changes a hurdle."""
    rows = store.conn.execute("SELECT run_id, decision_type, hurdle, record_json FROM meridian_runs WHERE account_id=? AND record_json NOT LIKE '%\"blocked_by_data\": true%' AND regime != 'Unclassified' ORDER BY run_at DESC LIMIT ?", (account_id, window)).fetchall()
    if not rows:
        return {"runs": 0, "findings": []}
    recs = [(r["decision_type"], r["hurdle"], json.loads(r["record_json"])) for r in rows]
    taken = sum(1 for d, _, _ in recs if d not in ("HOLD / MAINTAIN", "WAIT FOR A SPECIFIC TRIGGER", "NO ACTION"))
    actionable = sum(1 for d, h, rec in recs if rec.get("leaderboard") and rec["leaderboard"][0]["score"] >= h)
    passed = actionable - sum(1 for d, h, rec in recs if rec.get("leaderboard") and rec["leaderboard"][0]["score"] >= h and d not in ("HOLD / MAINTAIN", "WAIT FOR A SPECIFIC TRIGGER", "NO ACTION"))
    streak = 0
    for d, _, _ in recs:
        if d in ("HOLD / MAINTAIN", "WAIT FOR A SPECIFIC TRIGGER", "NO ACTION"):
            streak += 1
        else:
            break
    stats = {"runs": len(recs), "decisions_taken": taken, "runs_with_actionable_top_candidate": actionable,
             "opportunities_passed": passed, "no_trade_streak": streak, "as_of": to_iso(now)}
    findings = []
    if streak >= streak_trigger:
        latest = recs[0][2]
        board = latest.get("leaderboard", [])
        base = REGIME_HURDLES.get(latest["regime"], latest["hurdle"]["final"])
        top = board[0]["score"] if board else None
        findings = [
            f"{streak} consecutive runs without a trade: reviewing the process (no trade is forced).",
            f"universe size check: {len(board)}+ names scored; widen the universe if the best score ({top}) sits far below the hurdle ({latest['hurdle']['final']}) every run",
            f"hurdle calibration: regime '{latest['regime']}' base {base}, final {latest['hurdle']['final']}; compare against the score distribution of the leaderboard",
            f"risk-penalty and cash check: reserve cash scores {latest.get('reserve_cash_score')} and cash is {latest.get('cash_weight', 0):.0%} of the portfolio; confirm cash is not over-valued",
            f"agent caution check: disagreement {latest.get('agent_disagreement')}; look for agents that vote HOLD on most names",
            "missed-opportunity cost: see outcomes() for the since-decision return of anything that was passed",
        ]
    audit_id = "audit-" + hashlib.sha256(f"{account_id}{now.isoformat()}".encode()).hexdigest()[:12]
    store.conn.execute("INSERT OR IGNORE INTO paralysis_audits VALUES (?,?,?,?,?)", (audit_id, account_id, to_iso(now), json.dumps(stats), json.dumps(findings)))
    return {**stats, "findings": findings, "audit_id": audit_id}
