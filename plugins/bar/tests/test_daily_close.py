from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest
from joseph_trading_gw_bar import BarGateway

from .test_placement import Bar, CostRecord, Feed, ZeroCosts, command, kinds


def test_next_close_holds_until_later_daily_close():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), bar_class="daily")
    first = Bar()
    feed.push(first)
    assert list(gateway.poll()) == []
    order = command(timing="next_close")
    gateway.submit(order)
    assert kinds(list(gateway.poll())) == ["received"]
    later = replace(
        first, timestamp=first.timestamp + timedelta(days=4), trading_date=date(2026, 1, 5)
    )
    feed.push(later)
    reports = list(gateway.poll())
    assert kinds(reports) == ["placed", "fill"]
    assert reports[-1].price == later.close
    assert reports[-1].venue_clock == later.timestamp
    assert order.as_of == first.timestamp
    assert list(gateway.poll()) == []


def test_next_close_ignores_later_bar_on_decision_day():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), bar_class="daily")
    first = Bar()
    feed.push(first)
    list(gateway.poll())
    gateway.submit(command(timing="next_close"))
    list(gateway.poll())
    feed.push(replace(first, timestamp=first.timestamp + timedelta(hours=1)))
    assert list(gateway.poll()) == []
    feed.close()
    assert [(r.kind.value, r.reason) for r in gateway.poll()] == [("cancel", "window end")]


def test_next_close_rejects_unsupported_bar_class():
    gateway = BarGateway(Feed(), cost_inputs=ZeroCosts(), bar_class="minute")
    gateway.submit(command(timing="next_close"))
    assert [(r.kind.value, r.reason) for r in gateway.poll()] == [
        ("received", None),
        ("reject", "unsupported bar class"),
    ]


def test_cash_budget_maximal_quantity_at_next_close():
    class Costs:
        def cost(self, symbol, trading_day, at):
            return CostRecord(symbol, trading_day, at, rate=0.0005)

    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=Costs(), bar_class="daily")
    calls = []

    def resolve(**kwargs):
        calls.append(kwargs)
        return 0

    gateway.bind_fill_economics(resolve)
    first = Bar(close=1)
    feed.push(first)
    list(gateway.poll())
    gateway.submit(command(quantity=None, cash_budget=10, timing="next_close"))
    assert kinds(list(gateway.poll())) == ["received"]
    feed.push(
        replace(first, timestamp=first.timestamp + timedelta(days=1), trading_date=date(2026, 1, 2))
    )
    reports = list(gateway.poll())
    assert kinds(reports) == ["placed", "fill"]
    assert [call["quantity"] for call in calls] == [reports[-1].quantity]
    assert reports[-1].exact_quantity == "9.999999999999"
    assert reports[-1].terminal is True
    assert reports[-1].fee == 0


def test_standalone_exact_sell_preserves_adjacent_quantities():
    quantities = ("8.0000000000000001", "8.0000000000000002")
    assert float(quantities[0]) == float(quantities[1])
    for exact in quantities:
        feed = Feed()
        gateway = BarGateway(feed, cost_inputs=ZeroCosts(), bar_class="daily")
        first = Bar()
        feed.push(first)
        list(gateway.poll())
        gateway.submit(
            command(side="SELL", quantity=float(exact), exact_quantity=exact, timing="next_close")
        )
        list(gateway.poll())
        feed.push(
            replace(
                first, timestamp=first.timestamp + timedelta(days=1), trading_date=date(2026, 1, 2)
            )
        )
        fills = [r for r in gateway.poll() if r.kind.value == "fill"]
        assert len(fills) == 1
        assert fills[0].exact_quantity == exact


def test_exact_quantity_rejects_partial_and_synthesis():
    from joseph_trading_gw_bar.fill_synthesis import FillSynthesisConfig

    first = Bar()
    for options, reason in (
        ({"participation": 0.5}, "participation"),
        ({"synthesis": FillSynthesisConfig()}, "unsupported exact quantity synthesis"),
    ):
        feed = Feed()
        gateway = BarGateway(feed, cost_inputs=ZeroCosts(), bar_class="daily", **options)
        feed.push(first)
        list(gateway.poll())
        gateway.submit(command(side="SELL", exact_quantity="8", timing="next_close"))
        reports = list(gateway.poll())
        if "synthesis" not in options:
            feed.push(
                replace(
                    first,
                    timestamp=first.timestamp + timedelta(days=1),
                    trading_date=date(2026, 1, 2),
                )
            )
            reports += list(gateway.poll())
        assert not any(r.kind.value == "fill" for r in reports)
        assert any(r.reason == reason for r in reports)


def test_funding_without_decision_bar_is_rejected():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), bar_class="daily")
    gateway.submit(command(quantity=None, funding_order_ids=("sell",), timing="next_close"))
    reports = list(gateway.poll())
    assert [(r.kind.value, r.reason) for r in reports] == [
        ("received", None),
        ("reject", "no bar at as_of"),
    ]


@pytest.mark.parametrize("settings", [{"slippage_bp": 5}, {"slippage": 0.0005}])
@pytest.mark.parametrize("side,mark,expected", [("BUY", 2.2, 2.2011), ("SELL", 1.11, 1.109445)])
def test_daily_slippage_matches_estimate_and_exact_limit(settings, side, mark, expected):
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), bar_class="daily", **settings)
    first = Bar(close=mark)
    feed.push(first)
    list(gateway.poll())
    gateway.submit(
        command(side=side, type="LIMIT", price=expected, quantity=100, timing="next_close")
    )
    assert kinds(list(gateway.poll())) == ["received"]
    feed.push(
        replace(first, timestamp=first.timestamp + timedelta(days=1), trading_date=date(2026, 1, 2))
    )
    reports = list(gateway.poll())
    assert kinds(reports) == ["placed", "fill"]
    assert reports[-1].price == gateway.estimate_execution_price(side=side, price=mark) == expected
    if side == "BUY":
        assert Decimal(str(reports[-1].price)) * 100 == Decimal("220.11")


@pytest.mark.parametrize("bar_class", [None, "minute"])
def test_non_daily_slippage_keeps_existing_float_pricing(bar_class):
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), bar_class=bar_class, slippage_bp=5)
    feed.push(Bar(close=2.2))
    list(gateway.poll())
    gateway.submit(command(timing="same_close"))
    (fill,) = (r for r in gateway.poll() if r.kind.value == "fill")
    assert fill.price == gateway.estimate_execution_price(side="BUY", price=2.2) == 2.2 * 1.0005
