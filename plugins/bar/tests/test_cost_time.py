from dataclasses import replace
from datetime import timedelta

from joseph_trading_gw_bar import BarGateway, FillSynthesisConfig

from .test_placement import Bar, CostRecord, Feed, command


def test_each_sample_fill_uses_its_actual_clock_for_cost():
    class TimedCosts:
        def cost(self, symbol, trading_day, at):
            rate = 1 if at < Bar().timestamp + timedelta(minutes=5) else 2
            return CostRecord(symbol, trading_day, at, fixed_per_lot=rate)

    feed = Feed()
    gateway = BarGateway(
        feed,
        synthesis=FillSynthesisConfig(mode="sample", min_fills=10, max_fills=10, seed=42),
        cost_inputs=TimedCosts(),
        fill_timing="next_open",
    )
    gateway.submit(command(quantity=10))
    list(gateway.poll())
    feed.push(
        replace(Bar(), open_time=Bar().timestamp, timestamp=Bar().timestamp + timedelta(minutes=10))
    )
    fills = [r for r in gateway.poll() if r.kind == "fill"]
    assert len({f.venue_clock < Bar().timestamp + timedelta(minutes=5) for f in fills}) == 2
    assert all(
        f.fee
        == round(
            f.quantity * (1 if f.venue_clock < Bar().timestamp + timedelta(minutes=5) else 2)
            + 1e-10,
            2,
        )
        for f in fills
    )


def test_infeasible_sample_preserves_limit_and_warns_of_vwap():
    from .test_fill_synthesis import run

    fills = run(
        FillSynthesisConfig(mode="sample", min_fills=3, max_fills=3, price_tolerance_bps=1),
        order=command(quantity=4, type="LIMIT", price=95),
    )
    assert all(f.price <= 95 for f in fills)
    assert all(
        f.synthetic.review_warning and "reference_vwap" in f.synthetic.unmet_constraints
        for f in fills
    )
