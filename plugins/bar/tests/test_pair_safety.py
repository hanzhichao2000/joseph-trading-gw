from datetime import UTC, date, datetime, timedelta

import pytest
from joseph_trading_gw_bar import BarGateway

from .test_placement import Bar, Feed, ZeroCosts, command


def test_invalid_pair_never_executes_sell():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), bar_class="daily")
    for symbol in ("A", "B"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    gateway.submit(
        command("sell", symbol="A", side="SELL", timing="next_close", exact_quantity="8")
    )
    gateway.submit(
        command(
            "buy",
            symbol="B",
            quantity=None,
            funding_order_ids=("sell", "other"),
            timing="next_close",
        )
    )
    list(gateway.poll())
    for symbol in ("A", "B"):
        feed.push(
            Bar(
                symbol=symbol,
                timestamp=Bar().timestamp + timedelta(days=1),
                trading_date=date(2026, 1, 2),
            )
        )
    assert not any(r.kind.value in ("placed", "fill") for r in gateway.poll())


def test_duplicate_funding_reference_rejects_whole_pair():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), bar_class="daily")
    for symbol in ("A", "B", "C"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    gateway.submit(
        command("sell", symbol="A", side="SELL", timing="next_close", exact_quantity="8")
    )
    for name, symbol in (("buy1", "B"), ("buy2", "C")):
        gateway.submit(
            command(
                name, symbol=symbol, quantity=None, funding_order_ids=("sell",), timing="next_close"
            )
        )
    list(gateway.poll())
    for symbol in ("A", "B", "C"):
        feed.push(
            Bar(
                symbol=symbol,
                timestamp=Bar().timestamp + timedelta(days=1),
                trading_date=date(2026, 1, 2),
            )
        )
    assert not any(r.kind.value in ("placed", "fill") for r in gateway.poll())


def test_next_close_uses_decision_trading_date_not_utc_day():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), bar_class="daily")
    now = datetime(2026, 1, 1, 23, tzinfo=UTC)
    feed.push(Bar(timestamp=now, trading_date=date(2026, 1, 2)))
    list(gateway.poll())
    gateway.submit(command(as_of=now, timing="next_close"))
    list(gateway.poll())
    feed.push(Bar(timestamp=now + timedelta(hours=1), trading_date=date(2026, 1, 2)))
    assert list(gateway.poll()) == []


@pytest.mark.parametrize("sell_first", [False, True])
def test_duplicate_claim_across_batches_cancels_pending_pair(sell_first):
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), bar_class="daily")
    for symbol in ("A", "B", "C"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    sell = command("sell", symbol="A", side="SELL", timing="next_close", exact_quantity="8")
    buy = command(
        "buy", symbol="B", quantity=None, funding_order_ids=("sell",), timing="next_close"
    )
    if sell_first:
        gateway.submit(sell)
        list(gateway.poll())
        gateway.submit(buy)
    else:
        gateway.submit(sell)
        gateway.submit(buy)
    list(gateway.poll())
    gateway.submit(
        command("buy2", symbol="C", quantity=None, funding_order_ids=("sell",), timing="next_close")
    )
    reports = list(gateway.poll())
    assert {r.order_id for r in reports if r.kind.value in ("cancel", "reject")} == {
        "sell",
        "buy",
        "buy2",
    }
    for symbol in ("A", "B", "C"):
        feed.push(
            Bar(
                symbol=symbol,
                timestamp=Bar().timestamp + timedelta(days=1),
                trading_date=date(2026, 1, 2),
            )
        )
    assert list(gateway.poll()) == []


def test_invalid_buy_admission_cancels_pending_sell():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), bar_class="daily")
    feed.push(Bar(symbol="A"))
    list(gateway.poll())
    gateway.submit(
        command("sell", symbol="A", side="SELL", timing="next_close", exact_quantity="8")
    )
    gateway.submit(
        command("buy", symbol="B", quantity=None, funding_order_ids=("sell",), timing="next_close")
    )
    reports = list(gateway.poll())
    assert {r.order_id for r in reports if r.kind.value in ("reject", "cancel")} == {"sell", "buy"}
    feed.push(
        Bar(
            symbol="A", timestamp=Bar().timestamp + timedelta(days=1), trading_date=date(2026, 1, 2)
        )
    )
    assert list(gateway.poll()) == []


def test_cross_pair_reference_cancels_both_pending_pairs():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), bar_class="daily")
    for symbol in ("A", "B", "C", "D"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    for sell, buy, a, b in (("s1", "b1", "A", "B"), ("s2", "b2", "C", "D")):
        gateway.submit(
            command(sell, symbol=a, side="SELL", timing="next_close", exact_quantity="8")
        )
        gateway.submit(
            command(buy, symbol=b, quantity=None, funding_order_ids=(sell,), timing="next_close")
        )
    list(gateway.poll())
    gateway.submit(
        command(
            "cross", symbol="B", quantity=None, funding_order_ids=("s1", "s2"), timing="next_close"
        )
    )
    reports = list(gateway.poll())
    assert {r.order_id for r in reports if r.kind.value in ("cancel", "reject")} == {
        "s1",
        "b1",
        "s2",
        "b2",
        "cross",
    }
    for symbol in ("A", "B", "C", "D"):
        feed.push(
            Bar(
                symbol=symbol,
                timestamp=Bar().timestamp + timedelta(days=1),
                trading_date=date(2026, 1, 2),
            )
        )
    assert list(gateway.poll()) == []


def test_cyclic_funding_references_rejected():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), bar_class="daily")
    for symbol in ("A", "B"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    gateway.submit(
        command("a", symbol="A", quantity=None, funding_order_ids=("b",), timing="next_close")
    )
    gateway.submit(
        command("b", symbol="B", quantity=None, funding_order_ids=("a",), timing="next_close")
    )
    reports = list(gateway.poll())
    assert {r.order_id for r in reports if r.kind.value == "reject"} == {"a", "b"}
    assert list(gateway.poll()) == []


def test_buy_before_sell_across_polls_forms_pair():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), bar_class="daily")
    for symbol in ("A", "B"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    gateway.submit(
        command("buy", symbol="B", quantity=None, funding_order_ids=("sell",), timing="next_close")
    )
    assert [r.kind.value for r in gateway.poll()] == ["received"]
    gateway.submit(
        command("sell", symbol="A", side="SELL", timing="next_close", exact_quantity="8")
    )
    assert [r.kind.value for r in gateway.poll()] == ["received"]
    for symbol in ("A", "B"):
        feed.push(
            Bar(
                symbol=symbol,
                timestamp=Bar().timestamp + timedelta(days=1),
                trading_date=date(2026, 1, 2),
            )
        )
    assert [(r.order_id, r.kind.value) for r in gateway.poll()] == [
        ("sell", "placed"),
        ("sell", "fill"),
        ("buy", "placed"),
        ("buy", "fill"),
    ]


def test_invalid_later_sell_rejects_waiting_buy():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), bar_class="daily")
    for symbol in ("A", "B"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    gateway.submit(
        command("buy", symbol="B", quantity=None, funding_order_ids=("sell",), timing="next_close")
    )
    list(gateway.poll())
    gateway.submit(command("sell", symbol="A", side="SELL", timing="next_close"))
    reports = list(gateway.poll())
    assert {r.order_id for r in reports if r.kind.value in ("reject", "cancel")} == {"sell", "buy"}
    feed.push(
        Bar(
            symbol="A", timestamp=Bar().timestamp + timedelta(days=1), trading_date=date(2026, 1, 2)
        )
    )
    assert list(gateway.poll()) == []


def test_two_buys_before_sell_across_batches_never_execute_sell():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), bar_class="daily")
    for symbol in ("A", "B", "C"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    for name, symbol in (("buy1", "B"), ("buy2", "C")):
        gateway.submit(
            command(
                name, symbol=symbol, quantity=None, funding_order_ids=("sell",), timing="next_close"
            )
        )
        list(gateway.poll())
    gateway.submit(
        command("sell", symbol="A", side="SELL", timing="next_close", exact_quantity="8")
    )
    reports = list(gateway.poll())
    assert any(r.order_id == "sell" and r.kind.value == "reject" for r in reports)
    for symbol in ("A", "B", "C"):
        feed.push(
            Bar(
                symbol=symbol,
                timestamp=Bar().timestamp + timedelta(days=1),
                trading_date=date(2026, 1, 2),
            )
        )
    assert not any(r.kind.value in ("fill", "placed") for r in gateway.poll())


@pytest.mark.parametrize("buy_first", [True, False])
@pytest.mark.parametrize("same_poll", [True, False])
def test_both_submission_orders_bind_before_matching(buy_first, same_poll):
    from decimal import Decimal

    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), bar_class="daily")
    for symbol in ("A", "B"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    sell = command(
        "sell",
        symbol="A",
        side="SELL",
        quantity=8,
        exact_quantity="8.0000000000000001",
        timing="next_close",
    )
    buy = command(
        "buy", symbol="B", quantity=None, funding_order_ids=("sell",), timing="next_close"
    )
    first, second = (buy, sell) if buy_first else (sell, buy)
    gateway.submit(first)
    assert [(r.order_id, r.kind.value) for r in gateway.poll()] == [(first.order_id, "received")]
    gateway.submit(second)
    if not same_poll:
        assert [(r.order_id, r.kind.value) for r in gateway.poll()] == [
            (second.order_id, "received")
        ]
    for symbol in ("A", "B"):
        feed.push(
            Bar(
                symbol=symbol,
                timestamp=Bar().timestamp + timedelta(days=1),
                trading_date=date(2026, 1, 2),
            )
        )
    reports = list(gateway.poll())
    fills = [r for r in reports if r.kind.value == "fill"]
    assert [(r.order_id, r.kind.value) for r in reports if r.kind.value in ("placed", "fill")] == [
        ("sell", "placed"),
        ("sell", "fill"),
        ("buy", "placed"),
        ("buy", "fill"),
    ]
    assert [r.exact_quantity for r in fills] == ["8.0000000000000001", "8"]
    proceeds = Decimal(fills[0].exact_quantity) * Decimal(str(fills[0].price)) - Decimal(
        str(fills[0].fee)
    )
    spend = Decimal(fills[1].exact_quantity) * Decimal(str(fills[1].price)) + Decimal(
        str(fills[1].fee)
    )
    assert proceeds == Decimal("840.00000000000001050")
    assert spend == Decimal(840) and proceeds - spend == Decimal("0.00000000000001050")
    assert list(gateway.poll()) == []


def test_sell_then_buy_with_bars_in_same_poll_is_bound_before_matching():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), bar_class="daily")
    for symbol in ("A", "B"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    gateway.submit(
        command("sell", symbol="A", side="SELL", timing="next_close", exact_quantity="8")
    )
    list(gateway.poll())
    gateway.submit(
        command("buy", symbol="B", quantity=None, funding_order_ids=("sell",), timing="next_close")
    )
    for symbol in ("A", "B"):
        feed.push(
            Bar(
                symbol=symbol,
                timestamp=Bar().timestamp + timedelta(days=1),
                trading_date=date(2026, 1, 2),
            )
        )
    reports = list(gateway.poll())
    fills = [r for r in reports if r.kind.value == "fill"]
    assert [(r.order_id, r.exact_quantity) for r in fills] == [("sell", "8"), ("buy", "8")]
    assert reports.index(fills[0]) < reports.index(fills[1])
    assert fills[0].fee == fills[1].fee == 0
    assert fills[0].price == fills[1].price == 105
    assert list(gateway.poll()) == []
