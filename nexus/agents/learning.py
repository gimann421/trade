"""Learning loop (v2.0 section 12, v2.1 decision journal): does the score predict what happens next?

For every past MERIDIAN run old enough, compare each scored subject's forward return with its score (bucketed) and with each score
dimension (rank correlation). With too few observations the report says so and proposes nothing. Proposals are only ever PROPOSALS:
weights and hurdles are versioned config, changed by a reviewed commit, never silently by this loop.
"""
from __future__ import annotations

import json
from datetime import datetime

from ..ingestion import bars_known_at
from .scoring import WEIGHTS

MIN_OBS_FOR_PROPOSAL = 150
BUCKETS = ((0, 4, "<4"), (4, 6, "4-6"), (6, 8, "6-8"), (8, 10.01, ">=8"))


def _rank(x: list[float]) -> list[float]:
    order = sorted(range(len(x)), key=lambda i: x[i])
    r = [0.0] * len(x)
    for k, i in enumerate(order):
        r[i] = float(k)
    return r


def spearman(a: list[float], b: list[float]) -> float | None:
    if len(a) < 10:
        return None
    ra, rb = _rank(a), _rank(b)
    n = len(a)
    ma, mb = sum(ra) / n, sum(rb) / n
    cov = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    va, vb = sum((x - ma) ** 2 for x in ra), sum((y - mb) ** 2 for y in rb)
    return None if va == 0 or vb == 0 else cov / (va * vb) ** 0.5


def forward_observations(store, now: datetime, horizon_sessions: int = 20, account_id: str | None = None) -> list[dict]:
    q = "SELECT r.run_id, r.run_at, s.subject, s.kind, s.score, s.detail_json FROM meridian_scores s JOIN meridian_runs r USING (run_id) WHERE s.kind != 'RESERVE_CASH'"
    args: list = []
    if account_id:
        q += " AND r.account_id=?"
        args.append(account_id)
    out, cache = [], {}
    for r in store.conn.execute(q + " ORDER BY r.run_at", args):
        bars = cache.setdefault(r["subject"], bars_known_at(store, r["subject"], now))
        day = r["run_at"][:10]
        idx = [i for i, b in enumerate(bars) if b.session_date <= day]
        if not idx or idx[-1] + horizon_sessions >= len(bars):
            continue                                                  # outcome not yet known: never scored early
        i0 = idx[-1]
        out.append({"run_id": r["run_id"], "subject": r["subject"], "score": r["score"], "dims": json.loads(r["detail_json"])["dims"],
                    "fwd": bars[i0 + horizon_sessions].close / bars[i0].close - 1})
    return out


def calibration(store, now: datetime, horizon_sessions: int = 20, account_id: str | None = None) -> dict:
    obs = forward_observations(store, now, horizon_sessions, account_id)
    rep: dict = {"horizon_sessions": horizon_sessions, "observations": len(obs), "buckets": [], "score_ic": None, "dimension_ic": {}, "proposals": []}
    for lo, hi, name in BUCKETS:
        xs = [o["fwd"] for o in obs if lo <= o["score"] < hi]
        rep["buckets"].append({"score": name, "n": len(xs), "mean_forward_return": (sum(xs) / len(xs)) if xs else None})
    rep["score_ic"] = spearman([o["score"] for o in obs], [o["fwd"] for o in obs])
    for d in WEIGHTS:
        rep["dimension_ic"][d] = spearman([o["dims"].get(d, 5.0) for o in obs], [o["fwd"] for o in obs])
    if len(obs) < MIN_OBS_FOR_PROPOSAL:
        rep["status"] = f"insufficient data: {len(obs)} scored outcomes, need {MIN_OBS_FOR_PROPOSAL} before any weight or hurdle change is even proposed"
        return rep
    rep["status"] = "enough data for proposals (not applied automatically)"
    if rep["score_ic"] is not None and rep["score_ic"] <= 0:
        rep["proposals"].append("score has no positive rank correlation with forward returns: review the dimension definitions before trusting decisions")
    for d, ic in rep["dimension_ic"].items():
        if ic is not None and ic < -0.05:
            rep["proposals"].append(f"dimension '{d}' ranks names backwards (IC {ic:+.2f}); propose lowering its weight in the next scoring version")
    return rep
