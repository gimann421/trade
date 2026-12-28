import json
from types import SimpleNamespace

import pandas as pd
import pytest

from core import paper_runner as pr
from core import sleeves, snapshot_orders as so
from core.market_calendar import trading_days
from core.risk import ConfigError, load_risk_limits


class FakeAccount:
    """Just enough of the paper client: orders placed through core.broker.submit_order land in `orders` as filled."""

    def __init__(self, monkeypatch, equity=100_000.0):
        self.orders, self.sent = [], []
        self.client = SimpleNamespace(
            get_account=lambda: SimpleNamespace(equity=str(equity), last_equity=str(equity)),
            get_all_positions=lambda: [],
            get_orders=lambda request: list(self.orders))

        def submit(client, order, reasoning, strategy, **kw):
            self.sent.append((order, kw))
            self.orders.append(self.order(kw["client_order_id"], order.symbol, order.side, order.qty))

        monkeypatch.setattr("core.broker.submit_order", submit)

    @staticmethod
    def order(cid, symbol, side, qty, status="filled", filled=None):
        return SimpleNamespace(client_order_id=cid, symbol=symbol, side=side, status=status,
                               filled_qty=str(qty if filled is None else filled), submitted_at=pd.Timestamp("2026-10-15", tz="UTC"))


def test_sleeve_is_rebuilt_from_the_rules_own_filled_orders():
    orders = [FakeAccount.order("ruleA__2026-10-15__AAA__buy", "AAA", "buy", 10),
              FakeAccount.order("ruleA__2026-10-19__AAA__sell", "AAA", "sell", 4),
              FakeAccount.order("ruleA__2026-10-19__BBB__buy", "BBB", "buy", 7, status="partially_filled", filled=3),
              FakeAccount.order("ruleA__2026-10-19__CCC__buy", "CCC", "buy", 5, status="canceled", filled=0)]
    assert sleeves.sleeve_shares(orders) == {"AAA": 6.0, "BBB": 3.0}
    assert [o.symbol for o in sleeves.open_orders(orders)] == ["BBB"]


def test_rule_orders_ignore_other_rules_and_untagged_orders(monkeypatch):
    account = FakeAccount(monkeypatch)
    account.orders = [account.order("ruleA__d__AAA__buy", "AAA", "buy", 1), account.order("ruleAB__d__AAA__buy", "AAA", "buy", 9),
                      account.order(None, "AAA", "buy", 99)]
    assert [o.client_order_id for o in sleeves.rule_orders(account.client, "ruleA")] == ["ruleA__d__AAA__buy"]


def test_two_rules_on_the_same_stock_stay_separate(monkeypatch):
    account = FakeAccount(monkeypatch)
    account.orders = [account.order("momentum__2026-09-30__AAA__buy", "AAA", "buy", 10)]
    out = pr.place_sleeve_orders("reversal", ["AAA"], {"AAA": 100.0}, 5.0, "2026-10-15", lambda o: "test", client=account.client)
    assert [(o["symbol"], o["side"], o["qty"]) for o in out["orders"]] == [("AAA", "buy", 50)]      # 5% of 100k, none of momentum's shares
    assert account.sent[0][1]["client_order_id"] == "reversal__2026-10-15__AAA__buy"
    # next decision drops AAA: the reversal sleeve sells its own 50, momentum keeps its 10
    out = pr.place_sleeve_orders("reversal", [], {"AAA": 100.0}, 5.0, "2026-10-19", lambda o: "test", client=account.client)
    assert [(o["side"], o["qty"]) for o in out["orders"]] == [("sell", 50)]
    assert sleeves.sleeve_shares(sleeves.rule_orders(account.client, "momentum")) == {"AAA": 10.0}


def test_open_orders_stop_a_second_rebalance_and_missing_prices_are_reported(monkeypatch):
    account = FakeAccount(monkeypatch)
    account.orders = [account.order("r__d__AAA__buy", "AAA", "buy", 5, status="new", filled=0)]
    out = pr.place_sleeve_orders("r", ["AAA"], {"AAA": 10.0}, 5.0, "d2", lambda o: "t", client=account.client)
    assert out["orders"] == [] and "still open" in out["skipped"] and account.sent == []
    account = FakeAccount(monkeypatch)
    out = pr.place_sleeve_orders("r", ["AAA", "ZZZ"], {"AAA": 10.0}, 5.0, "d", lambda o: "t", client=account.client)
    assert out["unpriced"] == ["ZZZ"] and [o["symbol"] for o in out["orders"]] == ["AAA"]


def test_stop_check_leaves_late_orders_unsent(monkeypatch):
    account = FakeAccount(monkeypatch)
    out = pr.place_sleeve_orders("r", ["AAA", "BBB"], {"AAA": 10.0, "BBB": 10.0}, 5.0, "d", lambda o: "t",
                                 client=account.client, stop_check=lambda: len(account.sent) >= 1)
    assert [o["result"] for o in out["orders"]] == ["submitted", "late"] and len(account.sent) == 1


def test_signal_rule_orders_follow_the_position(monkeypatch):
    cfg = {"rule": "xlk", "symbol": "XLK", "allocation_pct": 5}
    account = FakeAccount(monkeypatch)
    monkeypatch.setattr("core.broker.get_paper_client", lambda: account.client)
    day = pd.Timestamp("2026-10-20")
    out = pr.execute_signal_orders(cfg, {"in_position": True}, 250.0, day)
    assert [(o["side"], o["qty"]) for o in out["orders"]] == [("buy", 20)]
    assert pr.execute_signal_orders(cfg, {"in_position": True}, 250.0, day + pd.Timedelta(days=1))["orders"] == []   # already there
    out = pr.execute_signal_orders(cfg, {"in_position": False}, 255.0, day + pd.Timedelta(days=2))
    assert [(o["side"], o["qty"]) for o in out["orders"]] == [("sell", 20)]


def test_risk_limits_allow_leverage_up_to_the_account_margin(tmp_path):
    path = tmp_path / "r.yaml"
    base = "max_position_pct: 5\nmax_open_positions: 250\nmax_order_notional: 5000\nmax_daily_loss_pct: 2\nallow_short: false\n"
    path.write_text(base + "max_gross_exposure_pct: 150\n")
    assert load_risk_limits(path).max_gross_exposure_pct == 150
    path.write_text(base + "max_gross_exposure_pct: 250\n")
    with pytest.raises(ConfigError):
        load_risk_limits(path)
    limits = load_risk_limits()                                    # the tracked file
    allocations = sum(c["allocation_pct"] for c in pr.load_tracked())
    assert allocations <= limits.max_gross_exposure_pct
    assert all(c["allocation_pct"] <= limits.max_position_pct for c in pr.load_tracked() if c.get("kind") == "signal")


# --- the 15:45 market-on-close run ------------------------------------------------------------

TODAY = pd.Timestamp("2026-10-21")                                 # a decision session of a rev5 two-session rule started 2026-10-15
TICKERS = [f"T{i:02d}" for i in range(20)]
CFG = {"rule": "stock_rev5_h2_band", "kind": "snapshot", "strategy_rule": "rev5_h2_band_s", "start": "2026-10-15",
       "initial_cash": 100000, "allocation_pct": 25}


class Clock:
    def __init__(self, at="2026-10-21 15:40"):
        self.now = pd.Timestamp(at, tz="America/New_York")
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += pd.Timedelta(seconds=seconds)


@pytest.fixture
def env(monkeypatch, tmp_path):
    skips = []
    monkeypatch.setattr(so.journal, "record", lambda action, reasoning, strategy, **kw: skips.append((action, reasoning)))
    index = trading_days("2026-10-01", "2026-10-20")
    closes = pd.DataFrame(100.0, index, TICKERS)
    snap = pd.Series({t: 100.0 - i for i, t in enumerate(TICKERS)})          # T19 fell the most
    membership = pd.Series([frozenset(TICKERS)], index=[pd.Timestamp("2026-01-01")])
    return SimpleNamespace(account=FakeAccount(monkeypatch), clock=Clock(), closes=closes, snap=snap, membership=membership,
                           out=tmp_path, skips=skips)


def go(env, execute, snap=None, **kw):
    snap = env.snap if snap is None else snap
    return so.run(execute, now_fn=env.clock, sleep_fn=env.clock.sleep, fetch_closes_fn=lambda *a, **k: env.closes,
                  snapshot_fn=lambda symbols, day: snap, membership=env.membership, client=env.account.client,
                  out_root=env.out, tracked=[CFG], **kw)


def test_dry_run_sends_and_writes_nothing(env, capsys):
    assert go(env, execute=False) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] and report["picks_list"] == ["T18", "T19"]
    assert env.account.sent == [] and not list(env.out.rglob("*.json"))


def test_execute_waits_for_the_bar_writes_the_decision_and_sends_day_market_orders_at_1555(env):
    assert go(env, execute=True) == 0
    assert env.clock.slept and env.clock.now.time() >= so.PLACE_AT       # orders wait for 15:55
    decision = json.loads((env.out / CFG["rule"] / "decisions" / "2026-10-21.json").read_text())
    assert decision["picks"] == ["T18", "T19"] and decision["snapshot_1545"]["T19"] == 81.0
    assert sorted(o.symbol for o, _ in env.account.sent) == ["T18", "T19"]
    for order, kw in env.account.sent:
        assert str(kw["time_in_force"].value) == "day" and kw["client_order_id"].startswith("stock_rev5_h2_band__2026-10-21__")
        assert order.qty == int(5_000 // order.price)      # 25% over two names is $12,500 each, cut to the 5% position cap
    # running it again changes nothing: stored decision, sleeve already at target
    sent = len(env.account.sent)
    assert go(env, execute=True) == 0 and len(env.account.sent) == sent


def test_previous_picks_are_held_inside_the_band(env):
    previous = env.out / CFG["rule"] / "decisions"
    previous.mkdir(parents=True)
    (previous / "2026-10-19.json").write_text(json.dumps({"picks": ["T17"]}))
    snap = env.snap.copy()
    snap["T17"] = 80.0                                             # rank 2 of 20: inside the top 30%, so it is kept
    go(env, execute=False)
    assert go(env, execute=True, snap=snap) == 0
    assert json.loads((previous / "2026-10-21.json").read_text())["picks"] == ["T17", "T19"]


def test_start_after_1555_sends_at_once(env, capsys):
    env.clock.now = pd.Timestamp("2026-10-21 15:57", tz="America/New_York")
    assert go(env, execute=True) == 0
    assert sorted(o.symbol for o, _ in env.account.sent) == ["T18", "T19"]
    assert all(str(kw["time_in_force"].value) == "day" for _, kw in env.account.sent)
    assert env.clock.now.time() < so.MARKET_BY


def test_start_too_close_to_the_close_sends_nothing_and_leaves_it_to_the_catch_up(env):
    env.clock.now = pd.Timestamp("2026-10-21 15:59", tz="America/New_York")
    assert go(env, execute=True) == 2
    assert env.account.sent == [] and "catch-up" in env.skips[0][1]


def test_sparse_snapshot_sends_nothing(env):
    assert go(env, execute=True, snap=env.snap.iloc[:10]) == 2
    assert env.account.sent == [] and "only 10 of 20" in env.skips[0][1]
    assert env.clock.now.time() >= so.RETRY_UNTIL                 # it kept asking until the deadline


def test_snapshot_published_late_is_waited_for(env):
    calls = []

    def snapshot(symbols, day):
        calls.append(env.clock.now)
        return env.snap.iloc[:0] if len(calls) < 4 else env.snap

    so_run = so.run(True, now_fn=env.clock, sleep_fn=env.clock.sleep, fetch_closes_fn=lambda *a, **k: env.closes,
                    snapshot_fn=snapshot, membership=env.membership, client=env.account.client, out_root=env.out, tracked=[CFG])
    assert so_run == 0 and len(calls) == 4 and sorted(o.symbol for o, _ in env.account.sent) == ["T18", "T19"]


def test_not_a_decision_day(env):
    env.clock.now = pd.Timestamp("2026-10-20 15:40", tz="America/New_York")
    assert go(env, execute=True) == 0 and env.account.sent == []


def test_early_close_days():
    assert so.early_close(pd.Timestamp("2026-11-27")) and so.early_close(pd.Timestamp("2026-12-24"))
    assert not so.early_close(pd.Timestamp("2026-10-21")) and not so.early_close(pd.Timestamp("2026-11-26"))


# --- catch-up of a missed decision ---------------------------------------------------------------

def catch(env, execute=True, hour="09:35", day="2026-10-22", history=None):
    env.clock.now = pd.Timestamp(f"{day} {hour}", tz="America/New_York")
    closes = pd.DataFrame(100.0, trading_days("2026-10-01", "2026-10-21"), TICKERS)
    return so.catch_up(execute, now_fn=env.clock, fetch_closes_fn=lambda *a, **k: closes,
                       history_snapshot_fn=history or (lambda symbols, day: env.snap), membership=env.membership,
                       client=env.account.client, out_root=env.out, tracked=[CFG])


def test_catch_up_places_a_missed_decision_at_the_next_open(env, capsys):
    assert catch(env) == 0                                         # 2026-10-21 was a decision session and nothing was sent
    assert sorted(o.symbol for o, _ in env.account.sent) == ["T18", "T19"]
    assert all(str(kw["time_in_force"].value) == "day" and "__2026-10-21__" in kw["client_order_id"] for _, kw in env.account.sent)
    assert json.loads((env.out / CFG["rule"] / "decisions" / "2026-10-21.json").read_text())["feed"] == "history, catch-up"
    sent = len(env.account.sent)
    assert catch(env) == 0 and len(env.account.sent) == sent       # a second run finds the sleeve at target and does nothing


def test_catch_up_uses_the_stored_decision_and_ignores_other_days(env):
    decisions = env.out / CFG["rule"] / "decisions"
    decisions.mkdir(parents=True)
    (decisions / "2026-10-21.json").write_text(json.dumps({"picks": ["T01"], "snapshot_1545": {"T01": 50.0}}))
    assert catch(env) == 0 and [o.symbol for o, _ in env.account.sent] == ["T01"]
    env2 = env.account.sent.copy()
    assert catch(env, day="2026-10-23") == 0 and env.account.sent == env2    # 10-22 was not a decision session


def test_catch_up_does_nothing_when_the_orders_went_out(env):
    assert go(env, execute=True) == 0
    sent = len(env.account.sent)
    assert catch(env) == 0 and len(env.account.sent) == sent


# --- refused orders do not stop the run ------------------------------------------------------------

def test_a_refused_order_is_logged_and_the_rest_still_go(monkeypatch):
    account = FakeAccount(monkeypatch)
    fake = __import__("core.broker", fromlist=["x"]).submit_order

    def submit(client, order, reasoning, strategy, **kw):
        if order.symbol == "BBB":
            raise RuntimeError("potential wash trade detected. use complex orders")
        return fake(client, order, reasoning, strategy, **kw)

    monkeypatch.setattr("core.broker.submit_order", submit)
    prices = {"AAA": 10.0, "BBB": 10.0, "CCC": 10.0}
    out = pr.place_sleeve_orders("r", ["AAA", "BBB", "CCC"], prices, 5.0, "d", lambda o: "t", client=account.client)
    assert [(o["symbol"], o["result"]) for o in out["orders"]] == [("AAA", "submitted"), ("BBB", "deferred"), ("CCC", "submitted")]
    # the next run only has the refused one left to send
    out = pr.place_sleeve_orders("r", ["AAA", "BBB", "CCC"], prices, 5.0, "d", lambda o: "t", client=account.client)
    assert [(o["symbol"], o["result"]) for o in out["orders"]] == [("BBB", "deferred")]


def test_opposite_open_order_of_another_rule_defers_without_calling_the_broker(monkeypatch):
    account = FakeAccount(monkeypatch)
    account.orders = [account.order("other__d__AAA__sell", "AAA", "sell", 1, status="accepted", filled=0)]
    out = pr.place_sleeve_orders("r", ["AAA", "BBB"], {"AAA": 10.0, "BBB": 10.0}, 5.0, "d", lambda o: "t", client=account.client)
    assert [(o["symbol"], o["result"]) for o in out["orders"]] == [("AAA", "deferred"), ("BBB", "submitted")]
    assert [o.symbol for o, _ in account.sent] == ["BBB"]


def test_catch_up_finishes_a_partly_sent_decision(env):
    sentinel = FakeAccount.order("stock_rev5_h2_band__2026-10-21__T19__buy", "T19", "buy", 61)
    env.account.orders.append(sentinel)
    assert catch(env) == 0 and [o.symbol for o, _ in env.account.sent] == ["T18"]


def test_planned_orders_fit_the_order_and_position_caps(monkeypatch):
    # 2026-11-02: 5% of $99,963 is $4,998, but the XLK order was sized to 29 shares = $5,052 and the risk check blocked it
    account = FakeAccount(monkeypatch, equity=99_963.0)
    out = pr.place_sleeve_orders("xlk", ["XLK"], {"XLK": 174.22}, 5.0, "2026-11-02", lambda o: "t", client=account.client)
    assert [(o["qty"], o["result"]) for o in out["orders"]] == [(28, "submitted")]
    # another rule already holds $2,000 of the name: this rule may add only what fits under the 5% cap
    account = FakeAccount(monkeypatch, equity=100_000.0)
    account.client.get_all_positions = lambda: [SimpleNamespace(symbol="AAA", market_value="2000", qty="20")]
    out = pr.place_sleeve_orders("r", ["AAA"], {"AAA": 100.0}, 10.0, "d", lambda o: "t", client=account.client)
    assert [o["qty"] for o in out["orders"]] == [30]               # cap 5000 - 2000 = 3000
    # one order never exceeds the per-order cap
    assert [o["qty"] for o in pr.plan_orders(["B"], {"B": 10.0}, {}, set(), 100_000, max_order=5000)] == [500]


def test_sleeve_shares_scale_only_orders_filled_before_the_split():
    from datetime import date

    def order(side, qty, day):
        return SimpleNamespace(symbol="SNDK", side=side, filled_qty=str(qty), filled_at=pd.Timestamp(day, tz="UTC"))
    splits = {"SNDK": [(date(2026, 11, 20), 8.0)]}
    # the real SNDK history of the 3-day rule: 1 share before the 8-for-1 split, then 5 / -6 / 5 after it
    h3 = [order("buy", 1, "2026-10-22"), order("sell", 1, "2026-10-29"), order("buy", 1, "2026-11-03"),
          order("buy", 5, "2026-11-24"), order("sell", 6, "2026-11-30"), order("buy", 5, "2026-12-14")]
    assert sleeves.sleeve_shares(h3, splits) == {"SNDK": 12.0}          # 1 * 8 + 5 - 6 + 5
    assert sleeves.sleeve_shares(h3) == {"SNDK": 5.0}                   # without split data: raw order units
    # an order on the ex-date itself is already in the new units
    assert sleeves.sleeve_shares([order("buy", 3, "2026-11-20")], splits) == {"SNDK": 3.0}
    # a 1-for-5 reverse split
    assert sleeves.sleeve_shares([order("buy", 10, "2026-01-05")], {"SNDK": [(date(2026, 2, 1), 0.2)]}) == {"SNDK": 2.0}


def test_stored_snapshot_is_put_on_the_split_adjusted_footing():
    from core.snapshot_tracker import unsplit_snapshot

    snap = pd.Series({"SNDK": 1394.0, "AAA": 101.0, "BBB": 50.0})
    close = pd.Series({"SNDK": 174.35, "AAA": 100.0})      # SNDK history divided by 8 after the split; BBB has no bar
    out = unsplit_snapshot(snap, close)
    assert out["SNDK"] == pytest.approx(1394.0 / 8)
    assert out["AAA"] == 101.0 and out["BBB"] == 50.0


def test_rule_orders_count_the_order_at_a_page_boundary_once():
    """The broker's `after` filter includes the boundary order, so page two repeats it; it must not be counted twice."""
    base = pd.Timestamp("2026-10-01", tz="UTC")
    every = [SimpleNamespace(id=f"id{i}", client_order_id=f"ruleA__d{i}__AAA__buy", symbol="AAA", side="buy", status="filled",
                             filled_qty="1", submitted_at=base + pd.Timedelta(minutes=i)) for i in range(620)]

    def get_orders(request):
        later = [o for o in every if pd.Timestamp(o.submitted_at) >= pd.Timestamp(request.after)]
        return later[:request.limit]

    out = sleeves.rule_orders(SimpleNamespace(get_orders=get_orders), "ruleA", since="2026-09-01")
    assert len(out) == 620 and sleeves.sleeve_shares(out) == {"AAA": 620.0}
