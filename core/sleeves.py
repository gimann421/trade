"""Per-rule sleeves inside the one shared paper account.

Alpaca nets every order into one position per symbol, so two rules holding the same stock cannot be
told apart from the account's positions. Instead every order carries a client_order_id that starts with
the rule id, and a rule's sleeve is rebuilt from the filled quantities of its own orders. The rule only
ever buys and sells its own shares, and its dollar budget is a fixed share of account equity
(allocation_pct in paper/tracked.json).

client_order_id = <rule>__<decision date>__<SYMBOL>__<side>. Alpaca rejects a repeated id, so running
the same rebalance twice cannot double the orders.
"""

from datetime import timezone

import pandas as pd
from alpaca.common.enums import Sort

SEP = "__"
OPEN_STATES = {"new", "partially_filled", "accepted", "pending_new", "accepted_for_bidding", "held",
               "pending_cancel", "pending_replace", "pending_review"}


def order_tag(rule: str, decision_date, symbol: str, side: str) -> str:
    return SEP.join((rule, str(decision_date), symbol, side))


def _status(order) -> str:
    return str(getattr(order.status, "value", order.status)).lower()


def _side(order) -> str:
    return str(getattr(order.side, "value", order.side)).lower()


def rule_orders(client, rule: str, since="2026-01-01") -> list:
    """Every order of this rule (any state), oldest first, found by the rule prefix of client_order_id."""
    from alpaca.trading.enums import QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest

    found, seen, after = [], set(), pd.Timestamp(since, tz="UTC").to_pydatetime()
    while True:
        batch = client.get_orders(GetOrdersRequest(status=QueryOrderStatus.ALL, limit=500, after=after, direction=Sort.ASC))
        if not batch:
            break
        # `after` is inclusive of the boundary order, so the next page repeats it: take each order id once
        found += [o for o in batch if str(o.client_order_id or "").startswith(rule + SEP)
                  and (getattr(o, "id", None) is None or o.id not in seen)]
        seen.update(o.id for o in batch if getattr(o, "id", None) is not None)
        last = max(pd.Timestamp(o.submitted_at) for o in batch)
        if len(batch) < 500:
            break
        after = last.tz_convert(timezone.utc).to_pydatetime() if last.tzinfo else last.to_pydatetime()
    return found


def _fill_date(order):
    """Date (UTC) the order filled; falls back to when it was submitted."""
    stamp = getattr(order, "filled_at", None) or getattr(order, "submitted_at", None) or getattr(order, "created_at", None)
    return pd.Timestamp(stamp).tz_convert("UTC").date() if stamp is not None else None


def split_ratio(symbol: str, filled_on, splits: dict | None) -> float:
    """Factor that turns shares bought or sold on filled_on into today's share units: the product of the
    ratios of the symbol's splits whose ex-date is after that day (an 8-for-1 split gives 8)."""
    ratio = 1.0
    for ex_date, factor in (splits or {}).get(symbol, ()):
        if filled_on is not None and filled_on < ex_date:
            ratio *= factor
    return ratio


def sleeve_shares(orders, splits: dict | None = None) -> dict[str, float]:
    """Shares the rule holds now, in today's share units: filled buys minus filled sells, zero positions dropped.

    splits maps a symbol to [(ex_date, ratio)]; an order filled before a split's ex-date is scaled by its ratio,
    so a mix of pre- and post-split orders adds up to what the account holds."""
    shares: dict[str, float] = {}
    for o in orders:
        filled = float(o.filled_qty or 0)
        if filled:
            filled *= split_ratio(o.symbol, _fill_date(o), splits)
            shares[o.symbol] = shares.get(o.symbol, 0.0) + (filled if _side(o) == "buy" else -filled)
    return {s: q for s, q in sorted(shares.items()) if abs(q) > 1e-9}


def open_orders(orders) -> list:
    return [o for o in orders if _status(o) in OPEN_STATES]
