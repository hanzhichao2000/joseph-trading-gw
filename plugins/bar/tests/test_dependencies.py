from dataclasses import replace
from datetime import timedelta

import pytest
from joseph_trading_gw_bar import BarGateway

from .test_placement import Bar, Feed, ZeroCosts, command


@pytest.mark.parametrize("days", [0, 1])
def test_roll(days):
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="next_open")
    bar = Bar()
    feed.push(bar)
    list(gateway.poll())
    gateway.submit(command("close", side="SELL"))
    gateway.submit(command("open", after=("close",)))
    list(gateway.poll())
    later = bar.timestamp + (timedelta(days=1) if days else timedelta(minutes=1))
    feed.push(replace(bar, timestamp=later, trading_date=later.date()))
    reports = list(gateway.poll())
    assert [(r.order_id, r.kind.value) for r in reports] == [
        ("close", "placed"),
        ("close", "fill"),
        ("open", "placed"),
        ("open", "fill"),
    ]


def test_unfilled_dependency_does_not_wait():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="next_open")
    bar = Bar()
    feed.push(bar)
    list(gateway.poll())
    gateway.submit(command("close", side="SELL"))
    gateway.submit(command("open", after=("close",)))
    list(gateway.poll())
    feed.push(replace(bar, timestamp=bar.timestamp + timedelta(minutes=1), limit_down=100))
    reports = list(gateway.poll())
    assert [(r.order_id, r.reason) for r in reports] == [
        ("close", "no fill at the bar"),
        ("open", "dependency unfilled"),
    ]
    feed.push(replace(bar, timestamp=bar.timestamp + timedelta(minutes=2)))
    assert list(gateway.poll()) == []


def test_roll_across_contracts_in_unfavourable_order():
    """The legs of a roll are two contracts. The opening leg's bar may be processed first."""
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="next_open")
    feed.push(Bar(symbol="NEW"))
    feed.push(Bar(symbol="OLD"))
    list(gateway.poll())
    gateway.submit(command("close", symbol="OLD", side="SELL"))
    gateway.submit(command("open", symbol="NEW", after=("close",)))
    list(gateway.poll())
    later = Bar().timestamp + timedelta(minutes=1)
    feed.push(Bar(symbol="NEW", timestamp=later))
    feed.push(Bar(symbol="OLD", timestamp=later))
    reports = list(gateway.poll())
    assert [(r.order_id, r.kind.value) for r in reports] == [
        ("close", "placed"),
        ("close", "fill"),
        ("open", "placed"),
        ("open", "fill"),
    ]


def test_a_dependency_chain_resolves_in_order():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="next_open")
    for symbol in ("A", "B", "C"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    gateway.submit(command("a", symbol="A", after=("b",)))
    gateway.submit(command("b", symbol="B", after=("c",)))
    gateway.submit(command("c", symbol="C"))
    list(gateway.poll())
    later = Bar().timestamp + timedelta(minutes=1)
    for symbol in ("A", "B", "C"):
        feed.push(Bar(symbol=symbol, timestamp=later))
    reports = list(gateway.poll())
    assert [(r.order_id, r.kind.value) for r in reports] == [
        ("c", "placed"),
        ("c", "fill"),
        ("b", "placed"),
        ("b", "fill"),
        ("a", "placed"),
        ("a", "fill"),
    ]


def test_a_later_fill_does_not_satisfy_a_dependency():
    """A's bar is at 10:00; the leg it waits for fills at 11:00 in the same poll."""
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="next_open")
    feed.push(Bar(symbol="A"))
    feed.push(Bar(symbol="B"))
    list(gateway.poll())
    gateway.submit(command("a", symbol="A", after=("b",)))
    gateway.submit(command("b", symbol="B"))
    list(gateway.poll())
    feed.push(Bar(symbol="A", timestamp=Bar().timestamp + timedelta(hours=1)))
    feed.push(Bar(symbol="B", timestamp=Bar().timestamp + timedelta(hours=2)))
    reports = list(gateway.poll())
    assert [(r.order_id, r.kind.value, r.reason) for r in reports] == [
        ("b", "placed", None),
        ("b", "fill", None),
        ("a", "cancel", "dependency unfilled"),
    ]


def test_a_waiting_order_takes_the_budget_that_remains():
    """An order waiting on another order is not placed yet and holds no share of the budget."""
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), participation=0.1, fill_timing="next_open")
    feed.push(Bar(symbol="S", volume=10))
    feed.push(Bar(symbol="X", volume=10))
    list(gateway.poll())
    gateway.submit(command("a", symbol="S", quantity=1, after=("c",)))
    gateway.submit(command("b", symbol="S", quantity=1))
    gateway.submit(command("c", symbol="X", quantity=1))
    list(gateway.poll())
    later = Bar().timestamp + timedelta(minutes=1)
    feed.push(Bar(symbol="S", timestamp=later, volume=10))
    feed.push(Bar(symbol="X", timestamp=later, volume=10))
    reports = list(gateway.poll())
    assert [(r.order_id, r.kind.value, r.reason) for r in reports] == [
        ("b", "placed", None),
        ("b", "fill", None),
        ("c", "placed", None),
        ("c", "fill", None),
        ("a", "cancel", "no fill at the bar"),
    ]
