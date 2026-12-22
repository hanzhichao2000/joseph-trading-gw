from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest
from joseph_trading_gw_bar import BarGateway

from .test_placement import Bar, CostRecord, Feed, command


class Costs:
    def cost(self, symbol, trading_day, at):
        return CostRecord(symbol, trading_day, at, rate=0.0005)


def pair():
    return (
        command(
            "sell",
            symbol="A",
            side="SELL",
            offset="CLOSE",
            quantity=10,
            exact_quantity="10",
        ),
        command("buy", symbol="B", quantity=None, funding_order_ids=("sell",)),
    )


def setup_pair(**settings):
    feed = Feed()
    gateway = BarGateway(
        feed, cost_inputs=Costs(), bar_class="daily", **settings, fill_timing="next_close"
    )
    for symbol in ("A", "B"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    sell, buy = pair()
    gateway.submit(sell)
    gateway.submit(buy)
    assert [r.kind.value for r in gateway.poll()] == ["received", "received"]
    return feed, gateway, sell, buy


def later(symbol, **kwargs):
    return replace(
        Bar(symbol=symbol),
        **(
            {"timestamp": Bar().timestamp + timedelta(days=1), "trading_date": date(2026, 1, 2)}
            | kwargs
        ),
    )


@pytest.mark.parametrize("price", [100, 110])
def test_pair_uses_actual_net_proceeds(price):
    feed, gateway, sell, buy = setup_pair()
    original = (sell.model_dump(), buy.model_dump())
    feed.push(later("B", close=1))
    feed.push(later("A", close=price))
    reports = list(gateway.poll())
    assert [(r.order_id, r.kind.value) for r in reports] == [
        ("sell", "placed"),
        ("sell", "fill"),
        ("buy", "placed"),
        ("buy", "fill"),
    ]
    sf, bf = reports[1], reports[3]
    assert sf.exact_quantity == "10"
    assert bf.terminal is True
    budget = Decimal(sf.exact_quantity) * Decimal(str(sf.price)) - Decimal(str(sf.fee))
    q = Decimal(bf.exact_quantity)
    fee = lambda x: (x * Decimal("0.0005")).quantize(Decimal("0.01"), rounding="ROUND_HALF_UP")
    assert q + fee(q) <= budget < q + Decimal("0.000000000001") + fee(q + Decimal("0.000000000001"))
    assert (sell.model_dump(), buy.model_dump()) == original
    assert list(gateway.poll()) == []


def test_missing_target_holds_both_until_joint_close():
    feed, gateway, _, _ = setup_pair()
    feed.push(later("A"))
    assert list(gateway.poll()) == []
    feed.push(
        later("A", timestamp=Bar().timestamp + timedelta(days=2), trading_date=date(2026, 1, 3))
    )
    feed.push(
        later("B", timestamp=Bar().timestamp + timedelta(days=2), trading_date=date(2026, 1, 3))
    )
    assert [r.kind.value for r in gateway.poll()] == ["placed", "fill", "placed", "fill"]


@pytest.mark.parametrize("first", ["A", "B"])
def test_pair_matches_common_close_across_polls(first):
    feed, gateway, _, _ = setup_pair()
    feed.push(later(first))
    assert list(gateway.poll()) == []
    feed.push(later("B" if first == "A" else "A"))
    reports = list(gateway.poll())
    assert [(r.order_id, r.kind.value) for r in reports] == [
        ("sell", "placed"),
        ("sell", "fill"),
        ("buy", "placed"),
        ("buy", "fill"),
    ]
    assert reports[1].exact_quantity == "10"
    assert list(gateway.poll()) == []


def test_pair_matches_earliest_common_close_in_multi_date_batch():
    feed, gateway, _, _ = setup_pair()
    feed.push(later("A", close=100))
    feed.push(later("B", close=1))
    feed.push(
        later(
            "A",
            timestamp=Bar().timestamp + timedelta(days=2),
            trading_date=date(2026, 1, 3),
            close=110,
        )
    )
    reports = list(gateway.poll())
    assert [(r.order_id, r.kind.value) for r in reports] == [
        ("sell", "placed"),
        ("sell", "fill"),
        ("buy", "placed"),
        ("buy", "fill"),
    ]
    assert reports[1].price == 100 and reports[1].trading_day == date(2026, 1, 2)


@pytest.mark.parametrize("mismatch", [False, True])
def test_sell_cost_failure_cancels_pair_without_fill(mismatch):
    class BadCosts:
        def cost(self, symbol, trading_day, at):
            if symbol == "A":
                return CostRecord("wrong", trading_day, at) if mismatch else None
            return CostRecord(symbol, trading_day, at)

    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=BadCosts(), bar_class="daily", fill_timing="next_close")
    for symbol in ("A", "B"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    for order in pair():
        gateway.submit(order)
    list(gateway.poll())
    feed.push(later("A"))
    feed.push(later("B"))
    reports = list(gateway.poll())
    assert [(r.order_id, r.kind.value, r.reason) for r in reports] == [
        ("sell", "cancel", "missing or mismatched cost input"),
        ("buy", "cancel", "dependency unfilled"),
    ]
    feed.push(
        later("A", timestamp=Bar().timestamp + timedelta(days=2), trading_date=date(2026, 1, 3))
    )
    feed.push(
        later("B", timestamp=Bar().timestamp + timedelta(days=2), trading_date=date(2026, 1, 3))
    )
    assert list(gateway.poll()) == []


def test_invalid_reference_rejected():
    gateway = BarGateway(Feed(), cost_inputs=Costs(), bar_class="daily", fill_timing="next_close")
    gateway.submit(command("buy", quantity=None, funding_order_ids=("missing",)))
    assert [r.kind.value for r in gateway.poll()] == ["received", "reject"]


@pytest.mark.parametrize("target", [{"volume": 0}, {"close": 0}, {"close": 100, "limit_up": 100}])
def test_untradeable_target_holds_pair(target):
    feed, gateway, _, _ = setup_pair()
    feed.push(later("A"))
    feed.push(later("B", **target))
    assert list(gateway.poll()) == []


def test_sell_unfilled_cancels_buy_dependency():
    feed, gateway, _, _ = setup_pair()
    feed.push(later("A", close=100, limit_down=100))
    feed.push(later("B"))
    assert list(gateway.poll()) == []


def test_buy_failure_after_sell_is_reported_without_duplicate_sell():
    feed, gateway, _, _ = setup_pair()
    feed.push(later("A", close=1))
    feed.push(later("B", close=1e20))
    reports = list(gateway.poll())
    assert [(r.order_id, r.kind.value) for r in reports] == [
        ("sell", "placed"),
        ("sell", "fill"),
        ("buy", "cancel"),
    ]
    assert reports[-1].reason == "no fill at the bar"
    assert reports[1].price == 1 and reports[1].exact_quantity == "10"
    assert list(gateway.poll()) == []


def test_slippage_makes_target_untradeable_before_sell():
    feed = Feed()
    gateway = BarGateway(
        feed, cost_inputs=Costs(), bar_class="daily", slippage=0.1, fill_timing="next_close"
    )
    for symbol in ("A", "B"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    for order in pair():
        gateway.submit(order)
    list(gateway.poll())
    feed.push(later("A"))
    feed.push(later("B", close=100, limit_up=105))
    assert list(gateway.poll()) == []


def test_filled_independent_sell_reference_is_rejected_without_rewriting_fill():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=Costs(), bar_class="daily", fill_timing="next_close")
    for symbol in ("A", "B"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    sell, buy = pair()
    gateway.submit(sell)
    list(gateway.poll())
    feed.push(later("A"))
    original = list(gateway.poll())
    assert [r.kind.value for r in original] == ["placed", "fill"]
    gateway.submit(buy)
    reports = list(gateway.poll())
    assert [(r.order_id, r.kind.value) for r in reports] == [("buy", "received"), ("buy", "reject")]
    assert list(gateway.poll()) == []


def test_unfilled_partial_sell_cancels_both_legs():
    feed = Feed()
    gateway = BarGateway(
        feed, cost_inputs=Costs(), bar_class="daily", participation=0.5, fill_timing="next_close"
    )
    for symbol in ("A", "B"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    for order in pair():
        gateway.submit(order)
    list(gateway.poll())
    feed.push(later("A", volume=10))
    feed.push(later("B", volume=10000))
    assert list(gateway.poll()) == []


def test_adjacent_exact_sell_quantities_retain_distinct_proceeds():
    results = []
    for exact in ("1186913.965087281795", "1186913.965087281796"):
        feed = Feed()
        gateway = BarGateway(feed, cost_inputs=Costs(), bar_class="daily", fill_timing="next_close")
        for symbol in ("A", "B"):
            feed.push(Bar(symbol=symbol))
        list(gateway.poll())
        gateway.submit(
            command(
                "sell",
                symbol="A",
                side="SELL",
                offset="CLOSE",
                quantity=float(exact),
                exact_quantity=exact,
            )
        )
        gateway.submit(pair()[1])
        list(gateway.poll())
        feed.push(later("A", close=1))
        feed.push(later("B", close=1))
        reports = list(gateway.poll())
        sell_fill, buy_fill = reports[1], reports[3]
        assert sell_fill.exact_quantity == exact
        budget = Decimal(exact) - Decimal(str(sell_fill.fee))
        bought = Decimal(buy_fill.exact_quantity)
        fee = lambda q: (q * Decimal("0.0005")).quantize(Decimal("0.01"), rounding="ROUND_HALF_UP")
        assert (
            bought + fee(bought)
            <= budget
            < bought + Decimal("0.000000000001") + fee(bought + Decimal("0.000000000001"))
        )
        assert list(gateway.poll()) == []
        results.append(budget)
    assert results[1] - results[0] == Decimal("0.000000000001")


def test_missing_buy_cost_after_sale_reports_buy_failure():
    class SellOnlyCosts(Costs):
        def cost(self, symbol, trading_day, at):
            return super().cost(symbol, trading_day, at) if symbol == "A" else None

    feed = Feed()
    gateway = BarGateway(
        feed, cost_inputs=SellOnlyCosts(), bar_class="daily", fill_timing="next_close"
    )
    for symbol in ("A", "B"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    for order in pair():
        gateway.submit(order)
    list(gateway.poll())
    feed.push(later("A"))
    feed.push(later("B"))
    reports = list(gateway.poll())
    assert [(r.order_id, r.kind.value) for r in reports] == [
        ("sell", "placed"),
        ("sell", "fill"),
        ("buy", "cancel"),
    ]
    assert "cost" in reports[-1].reason
    assert list(gateway.poll()) == []


def test_consumed_sell_cannot_fund_another_buy():
    feed, gateway, _, _ = setup_pair()
    feed.push(later("A"))
    feed.push(later("B"))
    first = list(gateway.poll())
    assert [(r.order_id, r.kind.value) for r in first].count(("sell", "fill")) == 1
    gateway.submit(command("second", symbol="B", quantity=None, funding_order_ids=("sell",)))
    reports = list(gateway.poll())
    assert [(r.order_id, r.kind.value) for r in reports] == [
        ("second", "received"),
        ("second", "reject"),
    ]
    assert list(gateway.poll()) == []


def test_cancelled_terminal_sell_cannot_be_funding_source():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=Costs(), bar_class="daily", fill_timing="next_close")
    for symbol in ("A", "B"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    sell, buy = pair()
    gateway.submit(sell)
    list(gateway.poll())
    gateway.cancel("sell")
    assert [r.kind.value for r in gateway.poll()] == ["cancel"]
    gateway.submit(buy)
    assert [(r.order_id, r.kind.value) for r in gateway.poll()] == [
        ("buy", "received"),
        ("buy", "reject"),
    ]


def test_exact_full_sale_funds_buy_without_residual():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=Costs(), bar_class="daily", fill_timing="next_close")
    for symbol in ("A", "B"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    for order in pair():
        gateway.submit(order)
    list(gateway.poll())
    feed.push(later("A", close=100))
    feed.push(later("B", close=1))
    reports = list(gateway.poll())
    sell_fill, buy_fill = reports[1], reports[3]
    proceeds = Decimal(sell_fill.exact_quantity) * Decimal(str(sell_fill.price)) - Decimal(
        str(sell_fill.fee)
    )
    spent = Decimal(buy_fill.exact_quantity) * Decimal(str(buy_fill.price)) + Decimal(
        str(buy_fill.fee)
    )
    assert proceeds == spent
    assert list(gateway.poll()) == []


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("bad", ["volume", "buy_limit", "sell_limit"])
def test_ineligible_common_close_does_not_block_later_close(split, bad):
    feed, gateway, _, _ = setup_pair()
    a = later("A", **({"limit_down": 105} if bad == "sell_limit" else {}))
    b = later(
        "B",
        **({"volume": 0} if bad == "volume" else {"limit_up": 105} if bad == "buy_limit" else {}),
    )
    feed.push(a)
    feed.push(b)
    if split:
        assert list(gateway.poll()) == []
    for symbol in ("A", "B"):
        feed.push(
            later(
                symbol, timestamp=Bar().timestamp + timedelta(days=2), trading_date=date(2026, 1, 3)
            )
        )
    reports = list(gateway.poll())
    assert [(r.order_id, r.kind.value) for r in reports] == [
        ("sell", "placed"),
        ("sell", "fill"),
        ("buy", "placed"),
        ("buy", "fill"),
    ]
    assert reports[1].trading_day == date(2026, 1, 3)


def test_pair_uses_remaining_budget_without_starving_unrelated_order():
    feed = Feed()
    gateway = BarGateway(
        feed, cost_inputs=Costs(), bar_class="daily", participation=0.5, fill_timing="next_close"
    )
    for symbol in ("A", "B"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    for order in (*pair(), command("other", symbol="A", quantity=5)):
        gateway.submit(order)
    list(gateway.poll())
    feed.push(later("A", volume=20))
    first = list(gateway.poll())
    assert [(r.order_id, r.kind.value) for r in first] == [("other", "placed"), ("other", "fill")]
    feed.push(later("B", volume=10000))
    assert list(gateway.poll()) == []
    for symbol in ("A", "B"):
        feed.push(
            later(
                symbol,
                volume=10000,
                timestamp=Bar().timestamp + timedelta(days=2),
                trading_date=date(2026, 1, 3),
            )
        )
    reports = list(gateway.poll())
    assert [(r.order_id, r.kind.value) for r in reports] == [
        ("sell", "placed"),
        ("sell", "fill"),
        ("buy", "placed"),
        ("buy", "fill"),
    ]
    assert reports[1].trading_day == date(2026, 1, 3)


def test_pair_does_not_starve_ready_deferred_order_on_same_bar():
    feed = Feed()
    gateway = BarGateway(
        feed, cost_inputs=Costs(), bar_class="daily", participation=0.5, fill_timing="next_close"
    )
    for symbol in ("A", "B", "C"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    for order in (
        *pair(),
        command("dependent", symbol="A", quantity=5, after=("anchor",)),
        command("anchor", symbol="C", quantity=1),
    ):
        gateway.submit(order)
    list(gateway.poll())
    feed.push(later("A", volume=20))
    feed.push(later("C", volume=20))
    feed.push(later("B", volume=10000))
    reports = list(gateway.poll())
    assert [(r.order_id, r.kind.value) for r in reports] == [
        ("anchor", "placed"),
        ("anchor", "fill"),
        ("dependent", "placed"),
        ("dependent", "fill"),
    ]
    for symbol in ("A", "B"):
        feed.push(
            later(
                symbol,
                volume=10000,
                timestamp=Bar().timestamp + timedelta(days=2),
                trading_date=date(2026, 1, 3),
            )
        )
    reports = list(gateway.poll())
    assert [(r.order_id, r.kind.value) for r in reports] == [
        ("sell", "placed"),
        ("sell", "fill"),
        ("buy", "placed"),
        ("buy", "fill"),
    ]
    assert reports[1].trading_day == date(2026, 1, 3)


def test_deferred_order_after_pair_cannot_spend_pair_budget_again():
    feed = Feed()
    gateway = BarGateway(
        feed, cost_inputs=Costs(), bar_class="daily", participation=0.5, fill_timing="next_close"
    )
    for symbol in ("A", "B"):
        feed.push(Bar(symbol=symbol))
    list(gateway.poll())
    for order in (
        *pair(),
        command("dependent", symbol="A", quantity=5, after=("sell",)),
    ):
        gateway.submit(order)
    list(gateway.poll())
    feed.push(later("A", volume=20))
    feed.push(later("B", volume=10000))
    reports = list(gateway.poll())
    assert [(r.order_id, r.kind.value) for r in reports] == [
        ("sell", "placed"),
        ("sell", "fill"),
        ("buy", "placed"),
        ("buy", "fill"),
        ("dependent", "cancel"),
    ]
    assert reports[-1].reason == "no fill at the bar"


def test_end_of_feed_clears_pair_bar_state():
    feed, gateway, _, _ = setup_pair()
    feed.push(later("A"))
    assert list(gateway.poll()) == []
    feed.close()
    assert [r.kind.value for r in gateway.poll()] == ["cancel", "cancel"]
    assert gateway._pairs == {}
    assert gateway._pair_bars == {}


def test_daily_pair_checks_and_fills_at_the_same_adjusted_prices():
    feed, gateway, _, _ = setup_pair(slippage_bp=5)
    feed.push(later("A", close=1.11))
    feed.push(later("B", close=2.2, limit_up=2.2011000000000003))
    assert [(r.order_id, r.price) for r in gateway.poll() if r.kind.value == "fill"] == [
        ("sell", 1.109445),
        ("buy", 2.2011),
    ]
