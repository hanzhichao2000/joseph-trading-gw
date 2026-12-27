from dataclasses import replace
from datetime import date, datetime, timedelta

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


def test_daily_next_open_rejects_participation_without_opening_volume() -> None:
    params = {"fill_timing": "next_open", "bar_class": "daily", "participation": 0.5}
    with pytest.raises(ValueError, match="opening volume"):
        BarGateway.validate_params(params)
    with pytest.raises(ValueError, match="opening volume"):
        BarGateway(Feed(), cost_inputs=ZeroCosts(), **params)


def test_daily_next_open_requires_real_open_clock() -> None:
    feed = Feed()
    session = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="next_open", bar_class="daily")
    feed.push(Bar(timestamp=datetime(2026, 1, 2, 15)))
    with pytest.raises(ValueError, match="open_time"):
        list(session.poll())


def test_daily_open_uses_open_time_and_does_not_backfill_intraday_orders() -> None:
    from datetime import date

    from .test_placement import command as order

    class Costs(ZeroCosts):
        def cost(self, symbol, trading_day, at):
            assert at == datetime(2026, 1, 2, 9, 30)
            return super().cost(symbol, trading_day, at)

    feed = Feed()
    session = BarGateway(feed, cost_inputs=Costs(), fill_timing="next_open", bar_class="daily")
    session.submit(order(as_of=datetime(2026, 1, 1, 15)))
    list(session.poll())
    feed.push(
        Bar(
            timestamp=datetime(2026, 1, 2, 15),
            trading_date=date(2026, 1, 2),
            open_time=datetime(2026, 1, 2, 9, 30),
            volume=100,
        )
    )
    reports = list(session.poll())
    fill = next(r for r in reports if r.kind.value == "fill")
    assert (fill.venue_clock, fill.price, fill.quantity) == (datetime(2026, 1, 2, 9, 30), 100, 8)
    session.submit(order("late", as_of=datetime(2026, 1, 2, 12)))
    received = list(session.poll())
    assert received[0].venue_clock == datetime(2026, 1, 2, 15)
    feed.close()
    assert all(r.kind.value != "fill" for r in session.poll())


def test_daily_open_rejects_unsupported_synthesis() -> None:
    from joseph_trading_gw_bar import FillSynthesisConfig

    with pytest.raises(ValueError, match="synthesis"):
        BarGateway(
            Feed(),
            cost_inputs=ZeroCosts(),
            fill_timing="next_open",
            bar_class="daily",
            synthesis=FillSynthesisConfig(),
        )


def test_daily_open_does_not_fill_intraday_order_on_same_bar() -> None:
    from datetime import date

    from .test_placement import command as order

    feed = Feed()
    session = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="next_open", bar_class="daily")
    session.submit(order(as_of=datetime(2026, 1, 2, 12)))
    list(session.poll())
    feed.push(
        Bar(
            timestamp=datetime(2026, 1, 2, 15),
            trading_date=date(2026, 1, 2),
            open_time=datetime(2026, 1, 2, 9, 30),
        )
    )
    assert all(report.kind.value != "fill" for report in session.poll())
    feed.push(
        Bar(
            timestamp=datetime(2026, 1, 3, 15),
            trading_date=date(2026, 1, 3),
            open_time=datetime(2026, 1, 3, 9, 30),
        )
    )
    fills = [report for report in session.poll() if report.kind.value == "fill"]
    assert len(fills) == 1
    assert fills[0].venue_clock == datetime(2026, 1, 3, 9, 30)


def test_unlimited_daily_opening_point_contract() -> None:
    from datetime import timedelta

    params = {"fill_timing": "next_open", "bar_class": "daily"}
    assert BarGateway.validate_params(params)["accepts_opening_points"] is True
    assert "accepts_opening_points" not in BarGateway.validate_params(
        {**params, "participation": 0}
    )
    with pytest.raises(ValueError, match="unsupported"):
        BarGateway.validate_params({**params, "accepts_opening_points": True})
    opening = datetime(2026, 1, 2, 9, 30)
    feed = Feed()
    session = BarGateway(feed, cost_inputs=ZeroCosts(), **params)
    from .test_placement import command as order

    session.submit(order(as_of=opening - timedelta(days=1)))
    list(session.poll())
    point = Bar(timestamp=opening, open_time=opening, high=100, low=100, close=100, volume=0)
    point.is_opening_point = True
    feed.push(point)
    assert any(r.kind.value == "fill" and r.quantity == 8 for r in session.poll())


def test_unmarked_equal_time_point_rejected() -> None:
    opening = datetime(2026, 1, 2, 9, 30)
    feed = Feed()
    session = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="next_open", bar_class="daily")
    feed.push(Bar(timestamp=opening, open_time=opening, high=100, low=100, close=100, volume=0))
    with pytest.raises(ValueError, match="open_time"):
        list(session.poll())


def test_marked_opening_point_with_earlier_open_time_is_rejected() -> None:
    from datetime import timedelta

    timestamp = datetime(2026, 1, 2, 15)
    point = Bar(timestamp=timestamp, open_time=timestamp - timedelta(hours=5))
    point.is_opening_point = True
    feed = Feed()
    feed.push(point)
    session = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="next_open", bar_class="daily")
    with pytest.raises(ValueError, match="open_time"):
        list(session.poll())


def test_explicit_minute_next_close_fails_before_opening_session() -> None:
    params = {"fill_timing": "next_close", "bar_class": "minute"}
    with pytest.raises(ValueError, match="next_close"):
        BarGateway.validate_params(params)
    with pytest.raises(ValueError, match="next_close"):
        BarGateway(Feed(), cost_inputs=ZeroCosts(), **params)


@pytest.mark.parametrize("actual", ["minute", None])
@pytest.mark.parametrize("declared", [None, "daily"])
def test_next_close_requires_confirmed_daily_execution(actual, declared) -> None:
    import joseph_trading_gw

    validate = getattr(joseph_trading_gw, "validate_gateway_execution", None)
    assert callable(validate), "execution context validation must be public"
    params = {"fill_timing": "next_close"}
    if declared is not None:
        params["bar_class"] = declared
    with pytest.raises(ValueError):
        validate("NaiveBarGateway", params, bar_class=actual)


def test_confirmed_daily_next_close_supplies_runtime_class() -> None:
    import joseph_trading_gw

    validate = getattr(joseph_trading_gw, "validate_gateway_execution", None)
    assert callable(validate), "execution context validation must be public"
    params = {"fill_timing": "next_close"}
    resolved = validate("NaiveBarGateway", params, bar_class="daily")
    assert params == {"fill_timing": "next_close"}
    assert resolved == {"fill_timing": "next_close", "bar_class": "daily"}
    feed = Feed()
    session = BarGateway(feed, cost_inputs=ZeroCosts(), **resolved)
    bar = Bar()
    feed.push(bar)
    list(session.poll())
    session.submit(command(bar))
    assert [report.kind.value for report in session.poll()] == ["received"]
    later = replace(bar, timestamp=bar.timestamp + timedelta(days=1), trading_date=date(2026, 1, 2))
    feed.push(later)
    assert [(report.kind.value, report.price) for report in session.poll()] == [
        ("placed", None),
        ("fill", later.close),
    ]


def test_confirmed_minute_next_open_remains_valid() -> None:
    import joseph_trading_gw

    validate = getattr(joseph_trading_gw, "validate_gateway_execution", None)
    assert callable(validate), "execution context validation must be public"
    params = {"fill_timing": "next_open", "bar_class": "minute"}
    assert validate("NaiveBarGateway", params, bar_class="minute") == params
    assert validate("NaiveBarGateway", {"fill_timing": "next_open"}, bar_class=None) == {
        "fill_timing": "next_open"
    }
    with pytest.raises(ValueError, match="differ"):
        validate("NaiveBarGateway", params, bar_class="daily")


def test_resolved_daily_next_open_rechecks_participation_limit() -> None:
    from joseph_trading_gw import validate_gateway_execution

    params = {"fill_timing": "next_open", "participation": 0.5}
    with pytest.raises(ValueError, match="opening volume"):
        validate_gateway_execution("NaiveBarGateway", params, bar_class="daily")


def test_invalid_bar_context_diagnostic_does_not_echo_parameters() -> None:
    from joseph_trading_gw import validate_gateway_execution

    params = {"fill_timing": "next_close", "bar_class": "daily", "post_close_time": "15:00"}
    with pytest.raises(ValueError) as error:
        validate_gateway_execution("NaiveBarGateway", params, bar_class="minute")
    assert "15:00" not in str(error.value)
    assert "next_close" in str(error.value) or "class" in str(error.value)
