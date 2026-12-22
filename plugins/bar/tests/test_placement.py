from collections import deque
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from joseph_api.execution import OrderCommand
from joseph_trading_gw_bar import BarGateway


@dataclass(frozen=True)
class CostRecord:
    symbol: str
    trading_date: date
    known_at: datetime
    rate: float = 0
    fixed_per_lot: float = 0
    multiplier: float = 1
    close_rate: float | None = None
    close_today_rate: float | None = None
    close_fixed_per_lot: float | None = None
    close_today_fixed_per_lot: float | None = None


class ZeroCosts:
    def cost(self, symbol, trading_day, at):
        return CostRecord(symbol, trading_day, at)


@dataclass
class Bar:
    symbol: str = "ABC"
    timestamp: datetime = datetime(2026, 1, 1, 9, 30)
    trading_date: date = date(2026, 1, 1)
    open: float = 100.0
    high: float = 110.0
    low: float = 90.0
    close: float = 105.0
    volume: float = 10.0
    limit_up: float | None = None
    limit_down: float | None = None
    open_time: datetime | None = None


class Feed:
    def __init__(self):
        self.bars = deque()
        self.closed = False

    def push(self, bar):
        self.bars.append(bar)

    def close(self):
        self.closed = True

    def fetch(self):
        return self.bars.popleft() if self.bars else None

    @property
    def ended(self):
        return self.closed and not self.bars


def command(order_id="o", **changes):
    values = {
        "order_id": order_id,
        "symbol": "ABC",
        "side": "BUY",
        "offset": "OPEN",
        "type": "MARKET",
        "quantity": 8,
        "as_of": Bar().timestamp,
    }
    return OrderCommand(**(values | changes))


def kinds(reports):
    return [r.kind.value for r in reports]


def test_feed_empty_is_not_window_end():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="next_open")
    feed.push(Bar())
    assert list(gateway.poll()) == []
    gateway.submit(command())
    assert kinds(list(gateway.poll())) == ["received"]
    assert list(gateway.poll()) == []
    feed.close()
    (report,) = list(gateway.poll())
    assert (report.kind.value, report.reason) == ("cancel", "window end")
    assert list(gateway.poll()) == []


def test_window_end_cancels_held_order_without_finalization():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="next_open")
    feed.push(Bar())
    list(gateway.poll())
    gateway.submit(command())
    assert kinds(list(gateway.poll())) == ["received"]
    feed.close()
    reports = list(gateway.poll())
    assert kinds(reports) == ["cancel"]
    assert reports[-1].reason == "window end"


def test_next_session():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="next_open")
    gateway.submit(command())
    list(gateway.poll())
    next_bar = replace(
        Bar(), timestamp=Bar().timestamp + timedelta(days=1), trading_date=date(2026, 1, 2)
    )
    feed.push(next_bar)
    reports = list(gateway.poll())
    assert kinds(reports) == ["placed", "fill"]
    assert reports[-1].trading_day == next_bar.trading_date
    assert reports[-1].venue_clock == next_bar.timestamp


def test_missing_same_close():
    gateway = BarGateway(Feed(), cost_inputs=ZeroCosts(), fill_timing="same_close")
    gateway.submit(command())
    reports = list(gateway.poll())
    assert kinds(reports) == ["received", "reject"]
    assert reports[-1].reason == "no bar at as_of"


def test_owner_cancel():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="next_open")
    feed.push(Bar())
    list(gateway.poll())
    gateway.submit(command("held"))
    list(gateway.poll())
    gateway.cancel("held")
    reports = list(gateway.poll())
    assert reports[0].reason == "cancelled by the order owner"
    assert reports[0].venue_clock == Bar().timestamp
    gateway.cancel("held")
    assert list(gateway.poll()) == []


def test_queued_owner_cancel():
    feed = Feed()
    feed.push(Bar())
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="next_open")
    list(gateway.poll())
    gateway.submit(command())
    gateway.cancel("o")
    reports = list(gateway.poll())
    assert kinds(reports) == ["received", "cancel"]
    assert reports[-1].reason == "cancelled by the order owner"


def test_a_cancellation_is_never_clocked_before_receipt():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="next_open")
    first = Bar()
    feed.push(first)
    list(gateway.poll())
    decided = first.timestamp + timedelta(minutes=5)
    gateway.submit(command(as_of=decided))
    list(gateway.poll())
    gateway.cancel("o")
    reports = list(gateway.poll())
    assert [(r.kind.value, r.venue_clock) for r in reports] == [("cancel", decided)]


def test_a_cancelled_order_is_never_clocked_before_receipt_on_an_earlier_bar():
    """A bar older than the order's decision must not clock its cancellation."""
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="next_open")
    first = Bar()
    feed.push(first)
    list(gateway.poll())
    decided = first.timestamp + timedelta(minutes=15)
    gateway.submit(command(as_of=decided))
    list(gateway.poll())
    gateway.cancel("o")
    feed.push(replace(Bar(), timestamp=decided - timedelta(minutes=5)))
    reports = list(gateway.poll())
    assert [(r.kind.value, r.venue_clock) for r in reports] == [("cancel", decided)]
