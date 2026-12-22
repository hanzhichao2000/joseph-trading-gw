from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

import pytest
from joseph_trading_gw_bar import BarGateway, FillSynthesisConfig

from .test_fill_synthesis import run
from .test_placement import Bar, CostRecord, Feed, ZeroCosts, command


@dataclass
class TimedBar(Bar):
    open_time: datetime = datetime(2026, 1, 2, 9, 30)


def test_overnight_next_open_uses_bar_interval_trading_day_and_fill_fee():
    class Costs:
        def cost(self, symbol, trading_day, at):
            assert trading_day == date(2026, 1, 2)
            rate = 0.2 if at < datetime(2026, 1, 2, 9, 30, 30) else 0.4
            return CostRecord(symbol, trading_day, at, fixed_per_lot=rate)

    feed = Feed()
    gw = BarGateway(
        feed,
        cost_inputs=Costs(),
        synthesis=FillSynthesisConfig(mode="sample", min_fills=3, max_fills=3, seed=3),
        fill_timing="next_open",
    )
    gw.submit(command(quantity=3, as_of=datetime(2026, 1, 1, 15)))
    list(gw.poll())
    bar = TimedBar(timestamp=datetime(2026, 1, 2, 9, 31), trading_date=date(2026, 1, 2))
    feed.push(bar)
    fills = [r for r in gw.poll() if r.kind == "fill"]
    assert len(fills) == 3
    assert all(
        bar.open_time <= f.venue_clock <= bar.timestamp and f.trading_day == date(2026, 1, 2)
        for f in fills
    )
    cutoff = datetime(2026, 1, 2, 9, 30, 30)
    assert {f.venue_clock < cutoff for f in fills} == {True, False}
    assert all(
        f.fee
        == float(
            (
                Decimal(str(f.quantity))
                * (Decimal("0.2") if f.venue_clock < cutoff else Decimal("0.4"))
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        )
        for f in fills
    )


@pytest.mark.parametrize("seed", range(30))
def test_sampling_at_limit_edge_stays_within_reference_tolerance(seed):
    fills = run(
        FillSynthesisConfig(
            mode="sample", min_fills=3, max_fills=3, seed=seed, price_tolerance_bps=10
        ),
        order=command(quantity=4, type="LIMIT", price=104.90),
    )
    assert all(104.895 <= f.price <= 104.90 for f in fills)
    assert all("reference_vwap" not in f.synthetic.unmet_constraints for f in fills)


@pytest.mark.parametrize("seed", range(30))
@pytest.mark.parametrize(
    ("side", "limit", "lower", "upper", "infeasible"),
    [
        ("BUY", 105.0, 105.0, 105.0, False),
        ("SELL", 105.0, 105.0, 105.0, False),
        ("BUY", 104.0, 104.0, 104.0, True),
        ("SELL", 106.0, 106.0, 106.0, True),
        ("SELL", 105.10, 105.10, 105.105, False),
    ],
)
def test_price_intersection_boundaries(seed, side, limit, lower, upper, infeasible):
    tolerance = 0 if limit == 105.0 else 10
    fills = run(
        FillSynthesisConfig(
            mode="sample", min_fills=3, max_fills=3, seed=seed, price_tolerance_bps=tolerance
        ),
        order=command(quantity=4, side=side, type="LIMIT", price=limit),
    )
    assert len(fills) == 3
    assert all(lower <= f.price <= upper for f in fills)
    vwap = sum(f.price * f.quantity for f in fills) / sum(f.quantity for f in fills)
    assert (abs(vwap - 105) > 105 * tolerance / 10000 + 1e-10) == infeasible
    assert all(("reference_vwap" in f.synthetic.unmet_constraints) == infeasible for f in fills)


def test_missing_open_time_conservatively_uses_bar_timestamp():
    feed = Feed()
    gw = BarGateway(
        feed,
        cost_inputs=ZeroCosts(),
        synthesis=FillSynthesisConfig(mode="sample", seed=2),
        fill_timing="same_close",
    )
    gw.submit(command())
    list(gw.poll())
    bar = replace(
        Bar(), timestamp=Bar().timestamp + timedelta(days=1), trading_date=date(2026, 1, 2)
    )
    feed.push(bar)
    assert all(f.venue_clock == bar.timestamp for f in gw.poll() if f.kind == "fill")
