from dataclasses import replace
from datetime import date, timedelta
from math import fsum

import pytest
from joseph_trading_gw_bar import BarGateway, FillSynthesisConfig

from .test_placement import Bar, CostRecord, Feed, ZeroCosts, command


class Costs:
    def cost(self, symbol, trading_day, at):
        return CostRecord(symbol, trading_day, at, fixed_per_lot=0.005)


def run(config, *, bar=None, order=None, costs=None):
    feed = Feed()
    gateway = BarGateway(feed, synthesis=config, cost_inputs=costs or Costs())
    bar = bar or Bar()
    feed.push(bar)
    list(gateway.poll())
    gateway.submit(order or command(timing="same_close", quantity=4))
    return [r for r in gateway.poll() if r.kind == "fill"]


def test_greedy_partial_fills_have_individual_rounded_fees():
    fills = run(FillSynthesisConfig(fills_per_bar=4))
    assert len(fills) == 4
    assert [r.quantity for r in fills] == [1, 1, 1, 1]
    assert [r.fee for r in fills] == [0.01] * 4
    assert len({r.report_id for r in fills}) == 4
    assert sum(r.price * r.quantity for r in fills) / 4 == 105
    assert all(r.synthetic.method == "greedy" for r in fills)


def test_sampling_is_seeded_and_bounded():
    cfg = FillSynthesisConfig(
        mode="sample", min_fills=2, max_fills=4, seed=3, price_tolerance_bps=5
    )
    first = run(cfg)
    assert first == run(cfg)
    assert first != run(replace(cfg, seed=4))
    assert 2 <= len(first) <= 4
    assert abs(sum(r.price * r.quantity for r in first) / 4 - 105) <= 105 * 5 / 10000


def test_infeasible_constraints_are_visible_and_never_overfill():
    bar = replace(Bar(), volume=1)
    order = command(timing="same_close", quantity=4, type="LIMIT", price=95)
    fills = run(FillSynthesisConfig(fills_per_bar=2), bar=bar, order=order)
    assert sum(r.quantity for r in fills) <= 4
    assert all(r.synthetic.review_warning for r in fills)
    assert {"volume", "reference_vwap"} <= set(fills[0].synthetic.unmet_constraints)


def test_cross_day_costs_and_missing_cost_fail_closed():
    class DayCosts:
        def cost(self, symbol, trading_day, at):
            if trading_day == date(2026, 1, 2):
                return CostRecord(symbol, trading_day, at, fixed_per_lot=0.02)
            return None

    bar = replace(
        Bar(), timestamp=Bar().timestamp + timedelta(days=1), trading_date=date(2026, 1, 2)
    )
    assert (
        run(
            FillSynthesisConfig(),
            bar=bar,
            order=command(timing="same_close", as_of=bar.timestamp, quantity=1),
            costs=DayCosts(),
        )[0].fee
        == 0.02
    )
    with pytest.raises(ValueError, match="cost"):
        run(FillSynthesisConfig(), costs=DayCosts())
    assert (
        run(
            FillSynthesisConfig(),
            costs=ZeroCosts(),
        )[0].fee
        == 0
    )


def test_sample_draws_distinct_prices_within_vwap_tolerance():
    fills = run(
        FillSynthesisConfig(mode="sample", min_fills=4, max_fills=4, seed=3, price_tolerance_bps=5)
    )
    assert len({fill.price for fill in fills}) > 1
    assert abs(sum(fill.price * fill.quantity for fill in fills) / 4 - 105) <= 105 * 5 / 10000


def test_default_synthesis_requires_admitted_costs():
    with pytest.raises(ValueError, match="cost"):
        BarGateway(Feed())


def test_sample_times_are_ordered_and_between_receipt_and_bar():
    feed = Feed()
    gw = BarGateway(
        feed,
        synthesis=FillSynthesisConfig(mode="sample", min_fills=4, max_fills=4, seed=42),
        cost_inputs=Costs(),
    )
    order = command(quantity=4)
    gw.submit(order)
    list(gw.poll())
    bar = replace(Bar(), timestamp=order.as_of + timedelta(minutes=10), open_time=order.as_of)
    feed.push(bar)
    reports = list(gw.poll())
    times = [r.venue_clock for r in reports if r.kind == "fill"]
    assert len(set(times)) > 1
    assert times == sorted(times)
    assert all(order.as_of <= t <= bar.timestamp for t in times)
    assert reports[0].venue_clock <= times[0]


def test_duplicate_order_id_cannot_fill_twice():
    feed = Feed()
    gw = BarGateway(feed, cost_inputs=Costs())
    feed.push(Bar())
    list(gw.poll())
    gw.submit(command(timing="same_close", quantity=4))
    list(gw.poll())
    with pytest.raises(ValueError, match="duplicate"):
        gw.submit(command(timing="same_close", quantity=4))


def test_invalid_config_rejected():
    for kwargs in (
        {"price_tolerance_bps": float("nan")},
        {"fee_rounding": "invalid"},
        {"fills_per_bar": 1.5},
    ):
        with pytest.raises(ValueError):
            FillSynthesisConfig(**kwargs)


def test_fee_rate_uses_notional_and_multiplier():
    class RateCosts:
        def cost(self, symbol, trading_day, at):
            return CostRecord(symbol, trading_day, at, rate=0.001, multiplier=10)

    fills = run(
        FillSynthesisConfig(), order=command(timing="same_close", quantity=2), costs=RateCosts()
    )
    assert fills[0].fee == 2.10


def test_metadata_reports_actual_sample_vwap_deviation():
    fills = run(
        FillSynthesisConfig(mode="sample", min_fills=4, max_fills=4, seed=3, price_tolerance_bps=5)
    )
    deviation = (sum(f.price * f.quantity for f in fills) / 4 / 105 - 1) * 10000
    assert all(f.synthetic.price_deviation_bps == pytest.approx(deviation) for f in fills)


@pytest.mark.parametrize("mode", ["greedy", "sample"])
@pytest.mark.parametrize("count", range(2, 11))
@pytest.mark.parametrize("quantity", [0.1, 0.2, 0.3, 0.4, 0.5, 0.7, 0.9, 1, 1.2, 2.3])
def test_synthetic_reports_conserve_the_admitted_quantity(mode, count, quantity):
    config = FillSynthesisConfig(
        mode=mode, fills_per_bar=count, min_fills=count, max_fills=count, seed=17
    )
    fills = run(config, order=command(timing="same_close", quantity=quantity))
    sizes = [f.quantity for f in fills]
    assert len(sizes) == count and min(sizes) > 0
    assert fsum(sizes) == quantity
    if mode == "greedy" and fsum([quantity / count] * count) == quantity:
        assert sizes == [quantity / count] * count


def test_four_equal_fills_keep_per_report_half_cent_rounding():
    class Schedule:
        def cost(self, symbol, trading_day, at):
            return CostRecord(
                symbol, trading_day, at, fixed_per_lot=1, close_today_fixed_per_lot=20
            )

    config = FillSynthesisConfig(fills_per_bar=4)
    for side, offset, fee in (("BUY", "OPEN", 0.03), ("SELL", "CLOSE_TODAY", 0.50)):
        fills = run(
            config,
            costs=Schedule(),
            order=command(timing="same_close", quantity=0.1, side=side, offset=offset),
        )
        assert [(r.quantity, r.fee) for r in fills] == [(0.025, fee)] * 4


def test_split_conserves_even_the_smallest_representable_quantity():
    from joseph_trading_gw_bar.fill_synthesis import split_quantities

    assert split_quantities(5e-324, [1.0] * 4) == [5e-324]


@pytest.mark.parametrize("quantity,count,unit_fee,size", [(1, 10, 0.05, 0.1), (0.07, 14, 1, 0.005)])
def test_equal_reports_at_half_cent_keep_the_same_fee(quantity, count, unit_fee, size):
    class Schedule:
        def cost(self, symbol, trading_day, at):
            return CostRecord(symbol, trading_day, at, fixed_per_lot=unit_fee)

    fills = run(
        FillSynthesisConfig(fills_per_bar=count),
        costs=Schedule(),
        order=command(timing="same_close", quantity=quantity),
    )
    assert [(f.quantity, f.fee) for f in fills] == [(size, 0.01)] * count
    assert fsum(f.quantity for f in fills) == quantity
