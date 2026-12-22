from datetime import datetime

import pytest
from joseph_api.execution import OrderCommand
from joseph_trading_gw_bar import BarGateway

from .test_placement import Bar, Feed, ZeroCosts


def command(bar: Bar) -> OrderCommand:
    return OrderCommand(
        order_id="order",
        symbol=bar.symbol,
        side="BUY",
        offset="OPEN",
        type="MARKET",
        quantity=1,
        as_of=bar.timestamp,
    )


def gateway(feed: Feed, fill_timing: str) -> BarGateway:
    try:
        return BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing=fill_timing)
    except TypeError as exc:
        pytest.fail(f"session fill policy is not accepted: {exc}")


def test_fill_policy_is_required() -> None:
    with pytest.raises(ValueError, match="fill_timing"):
        BarGateway(Feed(), cost_inputs=ZeroCosts())


def test_public_param_validation_requires_policy() -> None:
    with pytest.raises(ValueError, match="fill_timing"):
        BarGateway.validate_params({})
    with pytest.raises(ValueError, match="fill_timing"):
        BarGateway.validate_params({"fill_timing": "tomorrow"})
    effective = BarGateway.validate_params({"fill_timing": "next_open", "bar_class": "minute"})
    assert effective["fill_timing"] == "next_open"
    assert effective["bar_class"] == "minute"


def test_same_close_session_policy_fills_without_command_timing() -> None:
    feed = Feed()
    bar = Bar(timestamp=datetime(2026, 1, 1, 15))
    session = gateway(feed, "same_close")
    session.submit(command(bar))
    feed.push(bar)
    reports = list(session.poll())
    assert [(item.kind.value, item.price) for item in reports] == [
        ("received", None),
        ("placed", None),
        ("fill", 105.0),
    ]
