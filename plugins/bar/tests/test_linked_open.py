from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal

import pytest
from joseph_trading_gw_bar import BarGateway

from .test_placement import Bar, Feed, ZeroCosts, command


def setup_pair(*, cash=Decimal(0), sell_qty=10, buy_qty=20):
    feed = Feed()
    gw = BarGateway(
        feed,
        cost_inputs=ZeroCosts(),
        bar_class="daily",
        fill_timing="next_open",
        commission_bp=10,
        round_fees=False,
    )
    sell = command(
        "sell",
        symbol="A",
        side="SELL",
        offset="CLOSE",
        quantity=sell_qty,
        as_of=datetime(2026, 1, 1, 15),
    )
    buy = command("buy", symbol="B", quantity=buy_qty, as_of=sell.as_of)
    gw.submit_linked_open(sell, buy, account_id="account", available_cash=cash)
    assert [r.kind.value for r in gw.poll()] == ["received", "received"]
    return feed, gw


def opening(symbol, price, **kwargs):
    return replace(
        Bar(symbol=symbol),
        timestamp=datetime(2026, 1, 2, 15),
        open_time=datetime(2026, 1, 2, 9, 30),
        trading_date=date(2026, 1, 2),
        open=price,
        **kwargs,
    )


def test_linked_open_gap_resizes_to_whole_shares():
    feed, gw = setup_pair(cash=Decimal(10))
    feed.push(opening("A", 100))
    feed.push(opening("B", 120))
    reports = list(gw.poll())
    fills = [r for r in reports if r.kind.value == "fill"]
    assert [(r.order_id, r.price, r.quantity) for r in fills] == [
        ("sell", 100, 10),
        ("buy", 120, 8),
    ]
    assert [(r.order_id, r.reason) for r in reports if r.kind.value == "cancel"] == [
        ("buy", "unaffordable remainder")
    ]
    assert all(r.venue_clock == datetime(2026, 1, 2, 9, 30) for r in fills)
    assert (
        fills[1].quantity * fills[1].price + fills[1].fee
        <= 10 + fills[0].quantity * fills[0].price - fills[0].fee
    )


def test_failed_sell_skips_buy():
    feed, gw = setup_pair()
    feed.push(opening("A", 100, limit_down=100))
    feed.push(opening("B", 100))
    reports = list(gw.poll())
    assert not [r for r in reports if r.kind.value == "fill"]
    assert [(r.order_id, r.reason) for r in reports if r.kind.value == "cancel"] == [
        ("sell", "no fill at the bar"),
        ("buy", "dependency unfilled"),
    ]


def test_invalid_pair_is_atomic():
    feed = Feed()
    gw = BarGateway(feed, cost_inputs=ZeroCosts(), bar_class="daily", fill_timing="next_open")
    sell = command("s", side="SELL", offset="CLOSE", quantity=10)
    buy = command("b", quantity=1)
    with pytest.raises(ValueError):
        gw.submit_linked_open(sell, buy, account_id="", available_cash=Decimal(0))
    assert list(gw.poll()) == []


def test_feed_already_ready_is_not_consumed_before_pair_is_held():
    feed = Feed()
    gw = BarGateway(feed, cost_inputs=ZeroCosts(), bar_class="daily", fill_timing="next_open")
    sell = command("s", symbol="A", side="SELL", offset="CLOSE", quantity=10)
    buy = command("b", symbol="B", quantity=10)
    gw.submit_linked_open(sell, buy, account_id="a", available_cash=Decimal(0))
    feed.push(opening("A", 100))
    feed.push(opening("B", 100))
    assert [r.order_id for r in gw.poll() if r.kind.value == "fill"] == ["s", "b"]


def test_suspended_sell_cancels_buy():
    feed, gw = setup_pair()
    feed.push(opening("A", 100, volume=0))
    feed.push(opening("B", 100))
    reports = list(gw.poll())
    assert [(r.order_id, r.reason) for r in reports if r.kind.value == "cancel"] == [
        ("sell", "no fill at the bar"),
        ("buy", "dependency unfilled"),
    ]
    assert not any(r.kind.value == "fill" for r in reports)


def test_unsupported_gateway_does_not_claim_capability():
    gw = BarGateway(Feed(), cost_inputs=ZeroCosts(), fill_timing="same_close")
    assert not gw.supports_linked_open()


def test_purchase_review_observes_sell_before_buy():
    feed, gw = setup_pair()
    events = []

    class Resolver:
        def __call__(self, **kwargs):
            return 0

        def review_purchase(self, **kwargs):
            assert events == ["sell"]
            return "risk refused"

    gw.bind_fill_economics(Resolver())
    feed.push(opening("A", 100))
    feed.push(opening("B", 100))
    reports = []
    for report in gw.poll():
        reports.append(report)
        if report.order_id == "sell" and report.kind.value == "fill":
            events.append("sell")
    assert [(r.order_id, r.reason) for r in reports if r.kind.value == "cancel"] == [
        ("buy", "risk refused")
    ]
    assert not any(r.order_id == "buy" and r.kind.value == "fill" for r in reports)


def test_missing_buy_cost_does_not_undo_sell():
    feed, gw = setup_pair()
    original = gw._cost_inputs

    class SellOnly:
        def cost(self, symbol, trading_day, at):
            return original.cost(symbol, trading_day, at) if symbol == "A" else None

    gw._cost_inputs = SellOnly()
    feed.push(opening("A", 100))
    feed.push(opening("B", 100))
    reports = list(gw.poll())
    assert [r.order_id for r in reports if r.kind.value == "fill"] == ["sell"]
    assert [(r.order_id, r.reason) for r in reports if r.kind.value == "cancel"] == [
        ("buy", "missing or mismatched cost input")
    ]


@pytest.mark.parametrize("gross,shares,cash", [("0.97", 970, "2903"), ("1.00", 999, "0.1")])
def test_rotation_gap_has_whole_share_cash_bound(gross, shares, cash):
    feed, gw = setup_pair(cash=Decimal(cash), sell_qty=shares, buy_qty=shares)
    feed.push(opening("A", 100))
    feed.push(opening("B", 120))
    fills = [r for r in gw.poll() if r.kind.value == "fill"]
    assert len(fills) == 2, gross
    sell, buy = fills
    assert buy.quantity == int(buy.quantity)
    assert buy.quantity <= shares
    assert Decimal(str(buy.quantity)) * Decimal(str(buy.price)) + Decimal(str(buy.fee)) <= Decimal(
        cash
    ) + Decimal(str(sell.quantity)) * Decimal(str(sell.price)) - Decimal(str(sell.fee))


def test_missing_open_pair_can_be_cancelled_at_batch_end():
    feed, gw = setup_pair()
    feed.push(opening("A", 100))
    assert list(gw.poll()) == []
    gw.cancel("buy")
    reports = list(gw.poll())
    assert [(r.order_id, r.reason) for r in reports] == [
        ("sell", "cancelled by the order owner"),
        ("buy", "dependency unfilled"),
    ]
    assert not any(r.kind.value == "fill" for r in reports)


def test_missing_open_pair_is_cancelled_when_window_ends():
    feed, gw = setup_pair()
    feed.push(opening("A", 100))
    feed.close()
    reports = list(gw.poll())
    assert [(r.order_id, r.reason) for r in reports] == [
        ("sell", "window end"),
        ("buy", "window end"),
    ]


@pytest.mark.parametrize("trigger", [("sell", "fill"), ("buy", "placed")])
def test_linked_buy_cancel_between_reports(trigger):
    feed, gw = setup_pair(buy_qty=1)
    feed.push(opening("A", 100))
    feed.push(opening("B", 100))
    reports = []
    for report in gw.poll():
        event = (report.order_id, report.kind.value)
        reports.append(event)
        if event == trigger:
            gw.cancel("buy")
    expected = [("sell", "placed"), ("sell", "fill")]
    if trigger == ("buy", "placed"):
        expected.append(trigger)
    assert reports == [*expected, ("buy", "cancel")]
    assert list(gw.poll()) == []
