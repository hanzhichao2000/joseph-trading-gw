from joseph_trading_gw_bar import BarGateway

from .test_funding_pair import Costs, pair
from .test_placement import Bar, Feed, ZeroCosts, command


def test_post_end_same_close_does_not_execute_or_consume_budget():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), participation=1, fill_timing="same_close")
    bar = Bar()
    feed.push(bar)
    list(gateway.poll())
    feed.close()
    assert list(gateway.poll()) == []
    key = (bar.symbol, bar.trading_date, bar.timestamp)
    budget = gateway._bar_budgets[key]
    gateway.submit(command("late"))
    reports = list(gateway.poll())
    assert [(r.kind.value, r.reason) for r in reports] == [("cancel", "window end")]
    assert gateway._bar_budgets[key] == budget
    assert list(gateway.poll()) == []


def test_post_end_next_close_and_funding_orders_are_terminal():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=Costs(), bar_class="daily", fill_timing="same_close")
    for symbol in ("A", "B"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    feed.close()
    list(gateway.poll())
    sell, buy = pair()
    gateway.submit(sell)
    gateway.submit(buy)
    gateway.submit(command("late", symbol="A"))
    reports = list(gateway.poll())
    assert [(r.order_id, r.kind.value, r.reason) for r in reports] == [
        ("sell", "cancel", "window end"),
        ("buy", "cancel", "window end"),
        ("late", "cancel", "window end"),
    ]
    assert list(gateway.poll()) == []
    feed.push(Bar(symbol="A"))
    assert list(gateway.poll()) == []
