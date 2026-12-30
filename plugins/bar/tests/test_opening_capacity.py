from datetime import UTC, date, datetime

import pytest
from joseph_trading_gw_bar import BarGateway, FillSynthesisConfig

from .test_placement import Bar, Feed, ZeroCosts, command


def point(kind="open", capacity=5, **changes):
    values = {
        "timestamp": datetime(2026, 1, 2, 9, 30),
        "trading_date": date(2026, 1, 2),
        "open": 100,
        "high": 100,
        "low": 100,
        "close": 100,
        "volume": 0,
        "open_time": datetime(2026, 1, 2, 9, 30),
    }
    bar = Bar(**(values | changes))
    bar.execution_point = kind
    bar.opening_capacity = capacity
    return bar


def session(feed, **options):
    return BarGateway(
        feed,
        cost_inputs=ZeroCosts(),
        fill_timing="next_open",
        bar_class="opening_point",
        participation=0.5,
        **options,
    )


def test_classification_and_configuration():
    params = {"fill_timing": "next_open", "participation": 0.5}
    resolved = BarGateway.validate_execution(params.copy(), bar_class="opening_point")
    assert resolved["bar_class"] == "opening_point"
    assert BarGateway.validate_params(resolved)["accepts_opening_capacity"] is True
    assert "accepts_opening_capacity" not in BarGateway.validate_params(
        {"fill_timing": "next_open", "bar_class": "minute"}
    )
    for changes in (
        {"participation": 0},
        {"participation": None},
        {"fill_timing": "next_close"},
        {"fill_timing": "same_close"},
    ):
        with pytest.raises(ValueError):
            BarGateway.validate_params(resolved | changes)
    with pytest.raises(ValueError, match="confirmed"):
        BarGateway.validate_execution(resolved, bar_class=None)
    with pytest.raises(ValueError, match="synthesis"):
        session(Feed(), synthesis=FillSynthesisConfig())


def test_shared_capacity_and_valuation_does_not_match():
    feed = Feed()
    gateway = session(feed, slippage_bp=100)
    gateway.submit(command("a", quantity=3))
    gateway.submit(command("b", quantity=3))
    list(gateway.poll())
    feed.push(
        point(
            "valuation",
            None,
            timestamp=datetime(2026, 1, 1, 15),
            trading_date=date(2026, 1, 1),
            open_time=None,
        )
    )
    assert list(gateway.poll()) == []
    feed.push(point())
    reports = list(gateway.poll())
    fills = [r for r in reports if r.kind.value == "fill"]
    assert [(f.order_id, f.quantity, f.price, f.venue_clock) for f in fills] == [
        ("a", 2, 101, datetime(2026, 1, 2, 9, 30))
    ]
    assert [r.order_id for r in reports if r.kind.value == "cancel"] == ["a", "b"]
    feed.push(point("valuation", None, timestamp=datetime(2026, 1, 2, 15), open_time=None))
    assert not list(gateway.poll())
    feed.push(point())
    with pytest.raises(ValueError, match="duplicate"):
        list(gateway.poll())


@pytest.mark.parametrize(
    "kind,cap,changes",
    [
        (None, 1, {}),
        ("x", 1, {}),
        ("open", None, {}),
        ("open", 0, {}),
        ("open", float("nan"), {}),
        ("open", True, {}),
        ("open", 1, {"volume": 1}),
        ("open", 1, {"high": 101}),
        ("open", 1, {"open_time": None}),
        ("open", 1, {"open": 0, "high": 0, "low": 0, "close": 0}),
        ("valuation", 1, {}),
    ],
)
def test_rejects_invalid_points(kind, cap, changes):
    feed = Feed()
    gateway = session(feed)
    feed.push(point(kind, cap, **changes))
    with pytest.raises(ValueError):
        list(gateway.poll())


def test_marked_point_rejected_in_other_mode():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="next_open")
    feed.push(point())
    with pytest.raises(ValueError, match="execution point"):
        list(gateway.poll())


def test_amount_orders_and_linked_pair_are_unsupported():
    gateway = session(Feed())
    assert not gateway.supports_linked_open()
    with pytest.raises(ValueError, match="amount orders or funding pairs"):
        gateway.submit(command(quantity=None, cash_budget=100))


def test_legacy_open_marker_cannot_be_mixed():
    feed = Feed()
    gateway = session(feed)
    bar = point()
    bar.is_opening_point = True
    feed.push(bar)
    with pytest.raises(ValueError, match="invalid opening_point"):
        list(gateway.poll())


@pytest.mark.parametrize("field", ["open", "high", "low", "close", "volume"])
def test_boolean_prices_and_volume_rejected(field):
    feed = Feed()
    gateway = session(feed)
    bar = point(**{field: field != "volume"})
    feed.push(bar)
    with pytest.raises(ValueError, match="invalid opening_point"):
        list(gateway.poll())


def test_opening_point_preserves_float_slippage():
    feed = Feed()
    gateway = session(feed, slippage_bp=1)
    gateway.submit(command(quantity=1))
    list(gateway.poll())
    price = 6530.2
    feed.push(point(open=price, high=price, low=price, close=price))
    fill = next(r for r in gateway.poll() if r.kind.value == "fill")
    assert fill.price == price * (1 + 1 / 10000)


def public_session(feed):
    from joseph_trading_gw import open_session

    return open_session(
        "NaiveBarGateway",
        feed=feed,
        cost_inputs=ZeroCosts(),
        fill_timing="next_open",
        bar_class="opening_point",
        participation=0.5,
    )


def test_public_session_receives_queued_before_next_open():
    feed = Feed()
    gateway = public_session(feed)
    gateway.submit(command(quantity=8))
    feed.push(point(capacity=20))
    reports = list(gateway.reports())
    assert [r.kind.value for r in reports] == ["received", "placed", "fill"]
    assert reports[-1].quantity == 8
    assert reports[-1].venue_clock == datetime(2026, 1, 2, 9, 30)


def test_public_duplicate_batch_fails_before_any_report_or_fill():
    feed = Feed()
    gateway = public_session(feed)
    gateway.submit(command(quantity=1))
    assert [r.kind.value for r in gateway.reports()] == ["received"]
    feed.push(point())
    feed.push(point())
    seen = []
    with pytest.raises(ValueError, match="duplicate"):
        seen.extend(gateway.reports())
    assert seen == []
    feed.push(point())
    assert [r.kind.value for r in gateway.reports()] == ["placed", "fill"]


def test_public_valuation_cannot_be_followed_by_earlier_open():
    feed = Feed()
    gateway = public_session(feed)
    gateway.submit(command(quantity=1))
    list(gateway.reports())
    feed.push(point("valuation", None, timestamp=datetime(2026, 1, 2, 15), open_time=None))
    assert not list(gateway.reports())
    feed.push(point())
    with pytest.raises(ValueError, match="nondecreasing"):
        list(gateway.reports())
    feed.push(
        point(
            timestamp=datetime(2026, 1, 3, 9, 30),
            trading_date=date(2026, 1, 3),
            open_time=datetime(2026, 1, 3, 9, 30),
        )
    )
    assert [r.kind.value for r in gateway.reports()] == ["placed", "fill"]


def test_public_same_time_order_cannot_backfill_and_can_cancel():
    feed = Feed()
    gateway = public_session(feed)
    gateway.submit(command(quantity=1, as_of=datetime(2026, 1, 2, 9, 30)))
    feed.push(point())
    assert [r.kind.value for r in gateway.reports()] == ["received"]
    gateway.cancel("o")
    assert [r.kind.value for r in gateway.reports()] == ["cancel"]


def test_public_queued_order_at_window_end_is_cancelled():
    feed = Feed()
    gateway = public_session(feed)
    gateway.submit(command(quantity=1))
    feed.close()
    reports = list(gateway.reports())
    assert [r.kind.value for r in reports] == ["received", "cancel"]
    assert reports[-1].reason == "window end"


@pytest.mark.parametrize("invalid", ["duplicate", "backwards", "bad_capacity"])
def test_queued_batch_is_validated_before_received_or_fill(invalid):
    feed = Feed()
    gateway = public_session(feed)
    gateway.submit(command(quantity=1))
    feed.push(point())
    if invalid == "duplicate":
        feed.push(point())
    elif invalid == "backwards":
        feed.push(
            point(
                "valuation", None, timestamp=datetime(2026, 1, 1, 15), trading_date=date(2026, 1, 1)
            )
        )
    else:
        feed.push(point(capacity=0, symbol="OTHER"))
    seen = []
    with pytest.raises(ValueError):
        seen.extend(gateway.reports())
    assert seen == []
    feed.push(point())
    assert [r.kind.value for r in gateway.reports()] == ["received", "placed", "fill"]


def test_queued_cancellation_precedes_opening_match():
    feed = Feed()
    gateway = public_session(feed)
    gateway.submit(command(quantity=1))
    gateway.cancel("o")
    feed.push(point())
    assert [r.kind.value for r in gateway.reports()] == ["received", "cancel"]


def clock_at(day, hour, minute, aware):
    return datetime(2026, 1, day, hour, minute, tzinfo=UTC if aware else None)


def open_at(day, aware, **values):
    stamp = clock_at(day, 9, 30, aware)
    return point(timestamp=stamp, open_time=stamp, trading_date=date(2026, 1, day), **values)


@pytest.mark.parametrize("aware", [False, True])
@pytest.mark.parametrize("already_received", [False, True])
def test_public_rejects_incompatible_order_clock_before_acceptance_and_allows_id_retry(
    aware, already_received
):
    feed = Feed()
    gateway = public_session(feed)
    gateway.submit(command("a", quantity=1, as_of=clock_at(1, 9, 0, aware)))
    if already_received:
        assert [r.kind.value for r in gateway.reports()] == ["received"]
    with pytest.raises(ValueError, match="incompatible opening_point clocks"):
        gateway.submit(command("b", quantity=1, as_of=clock_at(1, 9, 0, not aware)))
    gateway.submit(command("b", quantity=1, as_of=clock_at(1, 9, 0, aware)))
    feed.push(open_at(2, aware, capacity=10))
    reports = list(gateway.reports())
    assert len([r for r in reports if r.kind.value == "fill"]) == 2
    assert {r.order_id for r in reports if r.kind.value == "fill"} == {"a", "b"}


@pytest.mark.parametrize("aware", [False, True])
@pytest.mark.parametrize("already_received", [False, True])
def test_public_mixed_feed_rejected_before_reports_or_budget_and_caller_resends(
    aware, already_received
):
    feed = Feed()
    gateway = public_session(feed)
    gateway.submit(command("a", quantity=1, as_of=clock_at(1, 9, 0, aware)))
    if already_received:
        assert [r.kind.value for r in gateway.reports()] == ["received"]
    feed.push(open_at(2, aware, capacity=10))
    feed.push(open_at(2, not aware, capacity=10, symbol="OTHER"))
    before = dict(gateway._plugin._bar_budgets)
    seen = []
    with pytest.raises(ValueError, match="incompatible opening_point clocks"):
        seen.extend(gateway.reports())
    assert not seen
    assert gateway._plugin._bar_budgets == before
    # The failed feed batch was fetched; a corrected batch must be sent again.
    feed.push(open_at(2, aware, capacity=10))
    reports = list(gateway.reports())
    assert [r.kind.value for r in reports] == (
        ["placed", "fill"] if already_received else ["received", "placed", "fill"]
    )


@pytest.mark.parametrize("aware", [False, True])
def test_first_feed_mixed_clock_does_not_choose_session_clock(aware):
    feed = Feed()
    gateway = public_session(feed)
    feed.push(open_at(2, aware))
    feed.push(open_at(2, not aware, symbol="OTHER"))
    with pytest.raises(ValueError, match="incompatible opening_point clocks"):
        list(gateway.reports())
    assert not gateway._plugin._bar_budgets
    gateway.submit(command("a", quantity=1, as_of=clock_at(1, 9, 0, not aware)))
    feed.push(open_at(2, not aware, capacity=10))
    assert [r.kind.value for r in gateway.reports()] == ["received", "placed", "fill"]


@pytest.mark.parametrize("aware", [False, True])
def test_terminal_order_still_pins_session_clock_and_rejected_id_can_retry(aware):
    feed = Feed()
    gateway = public_session(feed)
    gateway.submit(command("a", quantity=1, as_of=clock_at(1, 9, 0, aware)))
    feed.push(open_at(2, aware, capacity=10))
    assert [r.kind.value for r in gateway.reports()] == ["received", "placed", "fill"]
    with pytest.raises(ValueError, match="incompatible opening_point clocks"):
        gateway.submit(command("b", quantity=1, as_of=clock_at(2, 10, 0, not aware)))
    gateway.submit(command("b", quantity=1, as_of=clock_at(2, 10, 0, aware)))
    feed.push(open_at(3, aware, capacity=10))
    assert [r.kind.value for r in gateway.reports()] == ["received", "placed", "fill"]


@pytest.mark.parametrize("aware", [False, True])
def test_invalid_clock_batch_preserves_queued_cancellation(aware):
    feed = Feed()
    gateway = public_session(feed)
    gateway.submit(command("a", quantity=1, as_of=clock_at(1, 9, 0, aware)))
    gateway.cancel("a")
    feed.push(open_at(2, not aware))
    with pytest.raises(ValueError, match="incompatible opening_point clocks"):
        list(gateway.reports())
    assert not gateway._plugin._bar_budgets
    feed.push(open_at(2, aware))
    assert [r.kind.value for r in gateway.reports()] == ["received", "cancel"]


def test_invalid_later_limit_does_not_publish_or_consume_earlier_fill():
    feed = Feed()
    gateway = public_session(feed)
    gateway.submit(command("a", quantity=1))
    gateway.submit(command("b", symbol="OTHER", quantity=1))
    feed.push(point(capacity=10))
    feed.push(point(symbol="OTHER", capacity=10, limit_up="bad"))
    seen = []
    with pytest.raises(ValueError, match="price limit"):
        seen.extend(gateway.reports())
    assert not seen
    assert not gateway._plugin._bar_budgets
    feed.push(point(capacity=10))
    feed.push(point(symbol="OTHER", capacity=10))
    reports = list(gateway.reports())
    assert {r.order_id for r in reports if r.kind.value == "fill"} == {"a", "b"}


@pytest.mark.parametrize("aware", [False, True])
def test_first_observation_pins_clock_for_submissions_and_corrected_id(aware):
    feed = Feed()
    gateway = public_session(feed)
    feed.push(open_at(2, aware))
    assert list(gateway.reports()) == []
    with pytest.raises(ValueError, match="incompatible opening_point clocks"):
        gateway.submit(command("a", quantity=1, as_of=clock_at(2, 10, 0, not aware)))
    gateway.submit(command("a", quantity=1, as_of=clock_at(2, 10, 0, aware)))
    feed.push(open_at(3, aware, capacity=10))
    assert [r.kind.value for r in gateway.reports()] == ["received", "placed", "fill"]


@pytest.mark.parametrize("aware", [False, True])
def test_window_end_keeps_accepted_order_clock(aware):
    feed = Feed()
    gateway = public_session(feed)
    gateway.submit(command("a", quantity=1, as_of=clock_at(1, 9, 0, aware)))
    feed.close()
    reports = list(gateway.reports())
    assert [r.kind.value for r in reports] == ["received", "cancel"]
    assert reports[-1].reason == "window end"
    assert all((r.venue_clock.utcoffset() is not None) == aware for r in reports)


@pytest.mark.parametrize("fold", [0, 1])
def test_ambiguous_wall_time_rejected_before_reports_and_utc_retry(fold):
    from zoneinfo import ZoneInfo

    feed = Feed()
    gateway = public_session(feed)
    stamp = datetime(2026, 11, 1, 1, 10, tzinfo=ZoneInfo("America/New_York"), fold=fold)
    with pytest.raises(ValueError, match="ambiguous"):
        gateway.submit(command("a", quantity=1, as_of=stamp))
    start = stamp.astimezone(UTC)
    gateway.submit(command("a", quantity=1, as_of=start))
    end = start.replace(minute=40)
    valid = point(timestamp=end, open_time=end, trading_date=end.date())
    feed.push(valid)
    feed.push(point("valuation", None, timestamp=stamp, open_time=None, trading_date=end.date()))
    seen = []
    with pytest.raises(ValueError, match="ambiguous"):
        seen.extend(gateway.reports())
    assert not seen and not gateway._plugin._bar_budgets
    feed.push(valid)
    assert [r.kind.value for r in gateway.reports()].count("fill") == 1
    feed.push(
        point(
            "valuation",
            None,
            timestamp=stamp.replace(fold=1 - fold),
            open_time=None,
            trading_date=end.date(),
        )
    )
    with pytest.raises(ValueError, match="ambiguous"):
        list(gateway.reports())
