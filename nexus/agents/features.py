"""Price-derived features. Pure functions of daily bars known at decision time (no look-ahead, no I/O)."""
from __future__ import annotations

import math
from statistics import mean, pstdev

from ..domain.models import Bar


def lin(x: float | None, lo: float, hi: float) -> float:
    """Map x linearly from [lo, hi] to [0, 10], clipped. None -> neutral 5."""
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return 5.0
    if hi == lo:
        return 5.0
    return max(0.0, min(10.0, 10.0 * (x - lo) / (hi - lo)))


def _rets(c: list[float], n: int) -> list[float]:
    return [c[i] / c[i - 1] - 1 for i in range(len(c) - n, len(c)) if i > 0]


def compute(bars: list[Bar]) -> dict | None:
    """None when there is not enough history for a 200-day trend (the instrument is then a data gap, not a guess)."""
    if len(bars) < 210:
        return None
    c = [b.close for b in bars]
    last = c[-1]
    sma50, sma200 = mean(c[-50:]), mean(c[-200:])
    r60 = _rets(c, 60)
    vol60 = pstdev(r60) * math.sqrt(252) if len(r60) > 1 else 0.0
    r20 = _rets(c, 20)
    vol20 = pstdev(r20) * math.sqrt(252) if len(r20) > 1 else 0.0
    n12 = len(c) >= 253
    hi252 = max(c[-252:])
    m12 = c[-22] / c[-253] - 1 if n12 else None
    steps = [c[-1 - 21 * k] / c[-22 - 21 * k] - 1 for k in range(0, min(12, (len(c) - 22) // 21))]
    gains = [max(r, 0) for r in _rets(c, 14)]
    losses = [max(-r, 0) for r in _rets(c, 14)]
    rsi = 100.0 if mean(losses) == 0 else 100 - 100 / (1 + mean(gains) / mean(losses))
    adv = mean(b.close * b.volume for b in bars[-20:])
    yr = c[-252:] if n12 else c
    ann_ret = (yr[-1] / yr[0]) ** (252 / max(len(yr) - 1, 1)) - 1
    return {
        "last": last, "sma50": sma50, "sma200": sma200, "trend200": last / sma200 - 1, "ext50": last / sma50 - 1,
        "mom6": c[-6] / c[-132] - 1, "mom12": m12, "vol60": vol60, "vol20": vol20, "dd252": last / hi252 - 1,
        "pos_months": (sum(1 for s in steps if s > 0) / len(steps)) if steps else 0.5, "rsi14": rsi, "adv_usd": adv,
        "ann_ret": ann_ret, "as_of": bars[-1].session_date, "n_bars": len(c),
    }


def daily_returns(bars: list[Bar], n: int = 120) -> dict[str, float]:
    c = {b.session_date: b.close for b in bars}
    d = sorted(c)[-(n + 1):]
    return {d[i]: c[d[i]] / c[d[i - 1]] - 1 for i in range(1, len(d))}


def correlation(a: dict[str, float], b: dict[str, float]) -> float | None:
    k = sorted(set(a) & set(b))
    if len(k) < 30:
        return None
    x, y = [a[i] for i in k], [b[i] for i in k]
    sx, sy = pstdev(x), pstdev(y)
    if sx == 0 or sy == 0:
        return None
    mx, my = mean(x), mean(y)
    return sum((p - mx) * (q - my) for p, q in zip(x, y)) / len(k) / (sx * sy)
