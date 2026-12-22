from dataclasses import replace
from datetime import timedelta

import pytest
from joseph_trading_gw_bar import BarGateway

from .test_placement import Bar, Feed, ZeroCosts, command, kinds


@pytest.mark.parametrize(
    "timing,side,price", [("same_close", "BUY", 115.5), ("next_open", "SELL", 90)]
)
def test_prices_slippage_and_day(timing, side, price):
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), slippage=0.1, fill_timing=timing)
    bar = Bar()
    feed.push(bar)
    list(gateway.poll())
    gateway.submit(command(side=side))
    reports = list(gateway.poll())
    if timing == "next_open":
        feed.push(replace(bar, timestamp=bar.timestamp + timedelta(minutes=1)))
        reports += list(gateway.poll())
    fill = next(r for r in reports if r.kind == "fill")
    assert fill.price == pytest.approx(price)
    assert fill.trading_day == bar.trading_date
    assert fill.report_id == "o_FILL"


def test_shared_decimal_participation():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), participation=0.3, fill_timing="same_close")
    feed.push(Bar())
    list(gateway.poll())
    gateway.submit(command("one", quantity=2))
    gateway.submit(command("two", quantity=2))
    reports = list(gateway.poll())
    assert [r.quantity for r in reports if r.kind == "fill"] == [2, 1]
    assert [(r.order_id, r.kind.value) for r in reports] == [
        ("one", "received"),
        ("one", "placed"),
        ("one", "fill"),
        ("two", "received"),
        ("two", "placed"),
        ("two", "fill"),
        ("two", "cancel"),
    ]
    assert reports[-1].reason == "participation"


@pytest.mark.parametrize(
    "side,changes",
    [("BUY", {"limit_up": 105}), ("SELL", {"limit_down": 105}), ("BUY", {"volume": 0})],
)
def test_limit_and_no_volume(side, changes):
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), participation=0.5, fill_timing="same_close")
    feed.push(replace(Bar(), **changes))
    list(gateway.poll())
    gateway.submit(command(side=side))
    reports = list(gateway.poll())
    assert kinds(reports) == ["received", "cancel"]
    assert reports[-1].reason == "no fill at the bar"


@pytest.mark.parametrize("side,close", [("BUY", 105), ("SELL", 95)])
def test_limit_order_outside_its_limit_does_not_fill(side, close):
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="same_close")
    feed.push(replace(Bar(), close=close))
    list(gateway.poll())
    gateway.submit(command(side=side, type="LIMIT", price=100))
    reports = list(gateway.poll())
    assert kinds(reports) == ["received", "cancel"]
    assert reports[-1].reason == "no fill at the bar"


@pytest.mark.parametrize("side,close", [("BUY", 95), ("SELL", 105)])
def test_limit_order_inside_its_limit_fills(side, close):
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="same_close")
    feed.push(replace(Bar(), close=close))
    list(gateway.poll())
    gateway.submit(command(side=side, type="LIMIT", price=100))
    reports = list(gateway.poll())
    assert kinds(reports) == ["received", "placed", "fill"]


def test_limit_order_without_a_price_is_rejected():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="same_close")
    feed.push(Bar())
    list(gateway.poll())
    gateway.submit(command(type="LIMIT", price=None))
    reports = list(gateway.poll())
    assert kinds(reports) == ["received", "reject"]
