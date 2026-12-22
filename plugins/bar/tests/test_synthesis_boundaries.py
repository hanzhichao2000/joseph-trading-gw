from dataclasses import replace

import pytest
from joseph_trading_gw_bar import BarGateway, FillSynthesisConfig

from .test_fill_synthesis import run
from .test_placement import Bar, Feed, ZeroCosts, command


def test_zero_reference_rejected_before_generating_reports():
    with pytest.raises(ValueError, match="reference price"):
        run(FillSynthesisConfig(), bar=replace(Bar(), close=0))


def test_tiny_order_does_not_create_zero_sized_fills_or_overfill():
    quantity = 5e-324
    fills = run(FillSynthesisConfig(fills_per_bar=4), order=command(quantity=quantity))
    assert all(fill.quantity > 0 for fill in fills)
    assert sum(fill.quantity for fill in fills) <= quantity


@pytest.mark.parametrize("mode", ["greedy", "sample"])
@pytest.mark.parametrize(("participation", "expected"), [(0.0, 0), (0.5, 5)])
def test_synthesis_shares_explicit_participation_budget(mode, participation, expected):
    feed = Feed()
    gateway = BarGateway(
        feed,
        synthesis=FillSynthesisConfig(mode=mode),
        cost_inputs=ZeroCosts(),
        participation=participation,
        fill_timing="same_close",
    )
    feed.push(Bar())
    list(gateway.poll())
    for order_id in ("first", "second"):
        gateway.submit(command(order_id, quantity=4))
    reports = list(gateway.poll())
    assert sum(r.quantity for r in reports if r.kind == "fill") == pytest.approx(expected)
    assert reports[-1].kind == "cancel"


@pytest.mark.parametrize("mode", ["greedy", "sample"])
def test_synthesis_applies_configured_slippage(mode):
    feed = Feed()
    gateway = BarGateway(
        feed,
        synthesis=FillSynthesisConfig(mode=mode, price_tolerance_bps=0),
        cost_inputs=ZeroCosts(),
        slippage=0.02,
        fill_timing="same_close",
    )
    feed.push(Bar())
    list(gateway.poll())
    gateway.submit(command())
    prices = [r.price for r in gateway.poll() if r.kind == "fill"]
    assert prices
    assert prices == pytest.approx([107.1] * len(prices))


@pytest.mark.parametrize("mode", ["greedy", "sample"])
def test_synthesis_preserves_adverse_slippage_at_bar_edge(mode):
    feed = Feed()
    gateway = BarGateway(
        feed,
        synthesis=FillSynthesisConfig(mode=mode),
        cost_inputs=ZeroCosts(),
        slippage=0.02,
        fill_timing="same_close",
    )
    feed.push(replace(Bar(), high=105))
    list(gateway.poll())
    gateway.submit(command())
    fills = [r for r in gateway.poll() if r.kind == "fill"]
    assert fills
    assert fills[0].price == pytest.approx(107.1)
    assert "ohlc" in fills[0].synthetic.unmet_constraints


def test_sampling_cannot_offset_configured_slippage():
    feed = Feed()
    gateway = BarGateway(
        feed,
        synthesis=FillSynthesisConfig(
            mode="sample", min_fills=8, max_fills=8, price_tolerance_bps=50
        ),
        cost_inputs=ZeroCosts(),
        slippage=0.02,
        fill_timing="same_close",
    )
    feed.push(Bar())
    list(gateway.poll())
    gateway.submit(command())
    fills = [r for r in gateway.poll() if r.kind == "fill"]
    assert fills
    assert all(r.price >= 107.1 for r in fills)


@pytest.mark.parametrize("mode", ["greedy", "sample"])
@pytest.mark.parametrize(
    ("side", "limits"), [("BUY", {"limit_up": 105}), ("SELL", {"limit_down": 105})]
)
def test_synthesis_does_not_fill_at_exchange_price_limit(mode, side, limits):
    feed = Feed()
    gateway = BarGateway(
        feed,
        synthesis=FillSynthesisConfig(mode=mode),
        cost_inputs=ZeroCosts(),
        fill_timing="same_close",
    )
    feed.push(replace(Bar(), **limits))
    list(gateway.poll())
    gateway.submit(command(side=side))
    assert [r.kind.value for r in gateway.poll()] == ["received", "cancel"]
