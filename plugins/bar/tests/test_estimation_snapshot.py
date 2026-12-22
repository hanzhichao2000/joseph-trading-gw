from dataclasses import replace
from datetime import timedelta
from math import nextafter

import pytest
from joseph_trading_gw_bar import FillSynthesisConfig

import joseph_trading_gw
from joseph_trading_gw import open_session

from .test_placement import Bar, Feed
from .test_structured_costs import Record


class ChangingCosts:
    def __init__(self):
        self.rate = 0.001
        self.fixed = 2.0

    def cost(self, symbol, trading_day, at):
        return Record(
            symbol,
            trading_day,
            at,
            rate=self.rate,
            fixed_per_lot=self.fixed,
            multiplier=10,
        )


def snapshot_for(session, bar):
    return session.snapshot_estimates(
        symbols=frozenset({bar.symbol}), trading_day=bar.trading_date, at=bar.timestamp
    )


def snapshot_session(name, feed, cost_inputs, **options):
    return open_session(
        name,
        feed=feed,
        cost_inputs=cost_inputs,
        fill_timing="same_close",
        **options,
    )


def test_snapshot_matches_live_prices_and_continuous_fees():
    feed = Feed()
    costs = ChangingCosts()
    session = snapshot_session(
        "NaiveBarGateway",
        feed=feed,
        cost_inputs=costs,
        slippage_bp=100,
        commission_bp=5.01,
        synthesis=FillSynthesisConfig(fee_decimals=3),
    )
    bar = Bar()
    snapshot = snapshot_for(session, bar)
    config = snapshot.cost(bar.symbol, bar.timestamp)

    assert isinstance(snapshot, joseph_trading_gw.EstimationSnapshot)
    for side in ("BUY", "SELL"):
        assert snapshot.estimate_price(side, bar.close) == session.estimate_execution_price(
            side=side, price=bar.close
        )
    for quantity in (1, 2, 0.5, nextafter(0.5, 0.0), 0.1 + 0.2):
        assert snapshot.estimate_fee(config, bar.timestamp, 106.05, quantity) == (
            session.estimate_opening_fee(
                symbol=bar.symbol,
                trading_day=bar.trading_date,
                at=bar.timestamp,
                price=106.05,
                quantity=quantity,
            )
        )
    assert list(session.reports()) == []


def test_snapshot_freezes_unseen_parameters_and_new_decision_refreshes():
    feed = Feed()
    costs = ChangingCosts()
    session = snapshot_session("NaiveBarGateway", feed=feed, cost_inputs=costs)
    bar = Bar()
    snapshot = snapshot_for(session, bar)
    config = snapshot.cost(bar.symbol, bar.timestamp)
    before = snapshot.estimate_fee(config, bar.timestamp, 105, 0.75)

    costs.rate = 0.02
    costs.fixed = 8.0

    assert snapshot.estimate_fee(config, bar.timestamp, 105, 0.75) == before
    assert snapshot.estimate_fee(config, bar.timestamp, 105, 0.3) == 0.92
    refreshed = snapshot_for(session, bar)
    refreshed_config = refreshed.cost(bar.symbol, bar.timestamp)
    assert refreshed.estimate_fee(refreshed_config, bar.timestamp, 105, 0.3) == 8.7
    assert refreshed.estimate_fee(refreshed_config, bar.timestamp, 105, 0.75) == 21.75


def test_snapshot_has_no_live_authority_references():
    from decimal import Context

    feed = Feed()
    costs = ChangingCosts()
    session = snapshot_session("NaiveBarGateway", feed=feed, cost_inputs=costs)
    snapshot = snapshot_for(session, Bar())
    forbidden = (session, session._plugin, costs)

    for value in vars(snapshot).values():
        assert not isinstance(value, Context)
        assert not any(value is authority for authority in forbidden)
        assert getattr(value, "__self__", None) not in forbidden
        for cell in getattr(value, "__closure__", None) or ():
            assert not any(cell.cell_contents is authority for authority in forbidden)


def test_snapshot_rejects_out_of_scope_and_invalid_costs():
    feed = Feed()
    costs = ChangingCosts()
    session = snapshot_session("NaiveBarGateway", feed=feed, cost_inputs=costs)
    bar = Bar()
    snapshot = snapshot_for(session, bar)
    config = snapshot.cost(bar.symbol, bar.timestamp)

    with pytest.raises(ValueError, match="scope"):
        snapshot.cost("OTHER", bar.timestamp)
    with pytest.raises(ValueError, match="scope"):
        snapshot.cost(bar.symbol, bar.timestamp + timedelta(seconds=1))
    with pytest.raises(ValueError, match="scope"):
        snapshot.estimate_fee(
            replace(config, trading_date=bar.trading_date + timedelta(days=1)),
            bar.timestamp,
            105,
            1,
        )

    class Missing:
        def cost(self, symbol, trading_day, at):
            return None

    missing_session = snapshot_session("NaiveBarGateway", feed=Feed(), cost_inputs=Missing())
    with pytest.raises(ValueError, match="missing or mismatched"):
        snapshot_for(missing_session, bar)

    class Future:
        def cost(self, symbol, trading_day, at):
            return Record(symbol, trading_day, at + timedelta(seconds=1))

    future_session = snapshot_session("NaiveBarGateway", feed=Feed(), cost_inputs=Future())
    with pytest.raises(ValueError, match="not yet known"):
        snapshot_for(future_session, bar)


def test_snapshot_freezes_decimal_context_for_unseen_fractional_quantities():
    from decimal import ROUND_DOWN, ROUND_HALF_UP, getcontext

    feed = Feed()
    session = snapshot_session(
        "NaiveBarGateway", feed=feed, cost_inputs=ChangingCosts(), round_fees=False
    )
    bar = Bar()
    context = getcontext()
    original = context.prec, context.rounding
    try:
        context.prec = 28
        context.rounding = ROUND_HALF_UP
        snapshot = snapshot_for(session, bar)
        config = snapshot.cost(bar.symbol, bar.timestamp)
        expected = session.estimate_opening_fee(
            symbol=bar.symbol,
            trading_day=bar.trading_date,
            at=bar.timestamp,
            price=106.05,
            quantity=0.987654321,
        )
        expected_unseen = session.estimate_opening_fee(
            symbol=bar.symbol,
            trading_day=bar.trading_date,
            at=bar.timestamp,
            price=106.05,
            quantity=0.123456789,
        )

        context.prec = 6
        context.rounding = ROUND_DOWN
        assert snapshot.estimate_fee(config, bar.timestamp, 106.05, 0.987654321) == expected
        assert snapshot.estimate_fee(config, bar.timestamp, 106.05, 0.123456789) == expected_unseen

        refreshed = snapshot_for(session, bar)
        refreshed_config = refreshed.cost(bar.symbol, bar.timestamp)
        assert refreshed.estimate_fee(
            refreshed_config, bar.timestamp, 106.05, 0.123456789
        ) == session.estimate_opening_fee(
            symbol=bar.symbol,
            trading_day=bar.trading_date,
            at=bar.timestamp,
            price=106.05,
            quantity=0.123456789,
        )
    finally:
        context.prec, context.rounding = original


def test_snapshot_freezes_traps_exponent_range_and_clamp():
    from decimal import Inexact, Overflow, Underflow, getcontext

    feed = Feed()
    session = snapshot_session(
        "NaiveBarGateway", feed=feed, cost_inputs=ChangingCosts(), round_fees=False
    )
    bar = Bar()
    context = getcontext()
    original = (
        context.prec,
        context.rounding,
        context.Emin,
        context.Emax,
        context.clamp,
        dict(context.traps),
    )
    try:
        snapshot = snapshot_for(session, bar)
        config = snapshot.cost(bar.symbol, bar.timestamp)
        expected = snapshot.estimate_fee(config, bar.timestamp, 106.05, 0.987654321)
        large = snapshot.estimate_fee(config, bar.timestamp, 1e12, 1000)

        context.traps[Inexact] = True
        context.traps[Underflow] = True
        context.Emin = -9
        context.Emax = 9
        context.clamp = 1

        assert snapshot.estimate_fee(config, bar.timestamp, 106.05, 0.987654321) == expected
        assert snapshot.estimate_fee(config, bar.timestamp, 1e12, 1000) == large

        refreshed = snapshot_for(session, bar)
        refreshed_config = refreshed.cost(bar.symbol, bar.timestamp)
        with pytest.raises(Overflow):
            refreshed.estimate_fee(refreshed_config, bar.timestamp, 1e12, 1000)
    finally:
        context.prec, context.rounding, context.Emin, context.Emax, context.clamp = original[:5]
        context.traps.update(original[5])
