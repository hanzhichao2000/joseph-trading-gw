"""Optional, bounded tick-session seam; existing sessions are unchanged."""

from collections import deque
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from functools import wraps
from heapq import heappop, heappush
from importlib import import_module
from itertools import pairwise
from typing import Any, Concatenate, ParamSpec, Protocol, TypeVar, cast

from joseph_api.execution import ExecutionReport, ExecutionReportKind, OrderCommand

from .host import GatewayError, discover_gateways

_EXACT_CLOCK: type[datetime] | None
try:
    _EXACT_CLOCK = import_module("joseph_api.clock").EpochNanosecond
except ImportError:
    _EXACT_CLOCK = None


def _clock_matches(value: datetime, resolution: str) -> bool:
    if resolution == "nanosecond":
        return _EXACT_CLOCK is not None and type(value) is _EXACT_CLOCK
    return isinstance(value, datetime) and type(value) is not _EXACT_CLOCK


@dataclass(frozen=True)
class CheckedConfig:
    mode: str
    fill_policy: str
    resolution: str
    window_start: datetime
    window_end: datetime
    current_book_max_age_ns: int | None = None
    research_mode: str | None = None


@dataclass(frozen=True)
class Tick:
    """One observation; payload bytes have no host-defined encoding or economics."""

    symbol: str
    event_at: datetime
    received_at: datetime
    available_at: datetime
    visible_at: datetime
    sequence: int
    payload: bytes


@dataclass(frozen=True)
class TickGroup:
    ticks: tuple[Tick, ...]


class CheckedSource(Protocol):
    def next_group(self, *, until: datetime) -> TickGroup | None:
        """Return a whole group visible by until, without consuming later input."""
        ...


class CheckedPlugin(Protocol):
    gateway_id: str

    def submit_checked(self, command: OrderCommand, *, submitted_at: datetime) -> None: ...

    def cancel_checked(self, order_id: str, *, reason: str, cancelled_at: datetime) -> None: ...

    def activation_at(self, order_id: str) -> datetime | None: ...

    def match_group(self, group: TickGroup, *, eligible: frozenset[str]) -> None:
        """Match each eligible contract using its final group snapshot and trusted costs."""
        ...

    def drain_reports(self) -> Iterator[ExecutionReport]:
        """Read only; must not advance market input or match."""
        ...


class CurrentBookPlugin(CheckedPlugin, Protocol):
    def match_current(self, *, at: datetime, eligible: frozenset[str]) -> None:
        """Offer activated orders against the remaining budget of the last visible book."""
        ...


def _age_ns(at: datetime, visible: datetime) -> int:
    if _EXACT_CLOCK is not None and type(at) is _EXACT_CLOCK:
        return int(cast(Any, at).epoch_ns - cast(Any, visible).epoch_ns)
    age = at - visible
    return ((age.days * 86400 + age.seconds) * 1_000_000 + age.microseconds) * 1000


P = ParamSpec("P")
R = TypeVar("R")


def _stop_on_error(
    fn: Callable[Concatenate["CheckedSession", P], R],
) -> Callable[Concatenate["CheckedSession", P], R]:
    @wraps(fn)
    def wrapped(self: "CheckedSession", *args: P.args, **kwargs: P.kwargs) -> R:
        if self._failed:
            raise GatewayError("checked session failed")
        try:
            return fn(self, *args, **kwargs)
        except Exception:
            self._failed = True
            raise

    return cast(Callable[Concatenate["CheckedSession", P], R], wrapped)


class CheckedSession:
    def __init__(self, config: CheckedConfig, source: CheckedSource, plugin: CheckedPlugin):
        self._config = config
        self._source = source
        self._plugin = plugin
        self._orders: dict[str, tuple[str, datetime]] = {}
        self._remaining: dict[str, Decimal] = {}
        self._terminal: set[str] = set()
        self._report_ids: dict[str, ExecutionReport] = {}
        self._clocks: dict[str, datetime] = {}
        self._reports: deque[ExecutionReport] = deque()
        self._at = config.window_start
        self._last_received: datetime | None = None
        self._closed = False
        self._failed = False
        self._last_cutoff: datetime | None = None
        self._last_visible: dict[str, datetime] = {}
        self._activation_queue: list[tuple[datetime, int, str]] = []

    def _require_clock(self, value: datetime) -> datetime:
        if not _clock_matches(value, self._config.resolution):
            raise GatewayError("checked clock differs from declared resolution")
        return value

    @_stop_on_error
    def submit(self, command: OrderCommand, *, submitted_at: datetime) -> None:
        self._require_clock(submitted_at)
        self._require_clock(command.as_of)
        if self._closed or submitted_at != self._at:
            raise GatewayError("submission outside current window")
        if command.quantity is None or command.cash_budget is not None:
            raise GatewayError("checked session requires quantity orders")
        if command.order_id in self._orders or set(command.after) - self._orders.keys():
            raise GatewayError("duplicate order or unknown dependency")
        self._plugin.submit_checked(command, submitted_at=submitted_at)
        self._orders[command.order_id] = (command.symbol, submitted_at)
        self._clocks[command.order_id] = submitted_at
        self._remaining[command.order_id] = Decimal(str(command.quantity))
        self._collect(frozenset(), submitted_at)
        if self._config.fill_policy == "current_book" and command.order_id not in self._terminal:
            activation = self._activation(command.order_id, submitted_at)
            if activation == submitted_at:
                self._match_current(submitted_at, frozenset({command.order_id}))
            elif activation is not None and activation <= self._config.window_end:
                heappush(self._activation_queue, (activation, len(self._orders), command.order_id))

    def _activation(self, order_id: str, submitted: datetime) -> datetime | None:
        at = self._plugin.activation_at(order_id)
        if at is None:
            return None
        self._require_clock(at)
        if at < submitted:
            raise GatewayError("activation before submission")
        return at

    def _match_current(self, at: datetime, orders: frozenset[str]) -> None:
        if not orders:
            return
        max_age = self._config.current_book_max_age_ns
        assert max_age is not None
        allowed = frozenset(
            order_id
            for order_id in orders
            if (visible := self._last_visible.get(self._orders[order_id][0])) is not None
            and 0 <= _age_ns(at, visible) <= max_age
        )
        cast(CurrentBookPlugin, self._plugin).match_current(at=at, eligible=orders)
        self._collect(allowed, at)

    def _activate_through(
        self,
        until: datetime,
        *,
        inclusive: bool,
        matched_at_cutoff: frozenset[str] = frozenset(),
    ) -> None:
        while self._activation_queue:
            at = self._activation_queue[0][0]
            if at > until or (at == until and not inclusive):
                break
            orders: set[str] = set()
            while self._activation_queue and self._activation_queue[0][0] == at:
                _, _, order_id = heappop(self._activation_queue)
                if order_id not in self._terminal and (
                    at != until or order_id not in matched_at_cutoff
                ):
                    orders.add(order_id)
            self._match_current(at, frozenset(orders))

    @_stop_on_error
    def cancel(self, order_id: str) -> None:
        if self._closed or order_id not in self._orders:
            raise GatewayError("unknown order or closed session")
        self._collect(frozenset(), self._at)
        if order_id in self._terminal:
            return
        self._plugin.cancel_checked(order_id, reason="requested", cancelled_at=self._at)
        self._collect(frozenset(), self._at, cancellation_orders=frozenset({order_id}))

    def _collect(
        self,
        eligible: frozenset[str],
        until: datetime,
        *,
        cancellation_orders: frozenset[str] = frozenset(),
    ) -> set[str]:
        new_cancellations: set[str] = set()
        for report in self._plugin.drain_reports():
            self._require_clock(report.venue_clock)
            if report.order_id not in self._orders or report.gateway_id != self._plugin.gateway_id:
                raise GatewayError("unknown order or foreign gateway report")
            if report.venue_clock > until or report.venue_clock > self._config.window_end:
                raise GatewayError("report beyond deadline")
            previous_report = self._report_ids.get(report.report_id)
            if previous_report is not None and previous_report != report:
                raise GatewayError("conflicting duplicate report")
            is_duplicate = previous_report is not None
            if is_duplicate:
                self._reports.append(report)
                continue
            if report.venue_clock < self._clocks[report.order_id]:
                raise GatewayError("backwards report clock")
            if report.kind == ExecutionReportKind.CANCEL and report.order_id in cancellation_orders:
                if report.venue_clock != until:
                    raise GatewayError("cancellation report clock differs from request")
                new_cancellations.add(report.order_id)
            if report.kind == ExecutionReportKind.FILL and not is_duplicate:
                if report.order_id in self._terminal:
                    raise GatewayError("new fill after terminal report")
                if report.order_id not in eligible or report.venue_clock != until:
                    raise GatewayError(
                        "fill without eligible quote at the checked clock"
                        if self._config.fill_policy == "current_book"
                        else "fill without fresh eligible quote"
                    )
                assert report.quantity is not None
                remaining = self._remaining[report.order_id] - Decimal(str(report.quantity))
                if remaining < 0:
                    raise GatewayError("fill exceeds order quantity")
                if remaining > 0 and report.terminal is True:
                    raise GatewayError("terminal partial fill lacks remainder disposition")
                self._remaining[report.order_id] = remaining
                if remaining == 0:
                    self._terminal.add(report.order_id)
            if not is_duplicate and report.kind in (
                ExecutionReportKind.CANCEL,
                ExecutionReportKind.REJECT,
            ):
                self._terminal.add(report.order_id)
            self._report_ids[report.report_id] = report
            self._clocks[report.order_id] = report.venue_clock
            self._reports.append(report)
        return new_cancellations

    @_stop_on_error
    def advance_before(self, *, before: datetime) -> None:
        """Publish earlier activity without making any quote at the given clock eligible."""
        self._require_clock(before)
        if self._closed or not self._at <= before <= self._config.window_end:
            raise GatewayError("advance outside current window")
        if before == self._at:
            return
        if _EXACT_CLOCK is not None and type(before) is _EXACT_CLOCK:
            cutoff = cast(Any, _EXACT_CLOCK)(cast(Any, before).epoch_ns - 1)
        else:
            cutoff = before - timedelta(microseconds=1)
        if cutoff > self._at:
            self.advance(until=cutoff)

    @_stop_on_error
    def advance(self, *, until: datetime) -> None:
        self._require_clock(until)
        if self._closed or not self._at <= until <= self._config.window_end:
            raise GatewayError("advance outside current window")
        self._collect(frozenset(), self._at)
        current = self._config.fill_policy == "current_book"
        group_clock: datetime | None = None
        matched_at_clock: set[str] = set()
        while (group := self._source.next_group(until=until)) is not None:
            ticks = group.ticks
            if (
                not isinstance(ticks, tuple)
                or not ticks
                or any(not isinstance(t, Tick) or not isinstance(t.payload, bytes) for t in ticks)
            ):
                raise GatewayError("invalid tick group")
            for tick in ticks:
                for clock in (tick.event_at, tick.received_at, tick.available_at, tick.visible_at):
                    self._require_clock(clock)
            received = ticks[0].received_at
            visible = ticks[0].visible_at
            if (
                (
                    received < self._config.window_start
                    and (
                        self._config.research_mode != "im-b"
                        or any(t.event_at < self._config.window_start for t in ticks)
                    )
                )
                or visible > until
                or (self._last_received is not None and received <= self._last_received)
                or any(
                    t.received_at != received
                    or t.visible_at != visible
                    or t.available_at != ticks[0].available_at
                    or t.visible_at != max(t.event_at, t.received_at, t.available_at)
                    for t in ticks
                )
                or any(a.sequence >= b.sequence for a, b in pairwise(ticks))
            ):
                raise GatewayError("invalid, late or split tick group")
            if (
                visible < self._at
                or (group_clock is not None and visible < group_clock)
                or (self._last_cutoff is not None and visible <= self._last_cutoff)
            ):
                raise GatewayError("closed visible group")
            if current and visible != group_clock:
                if group_clock is not None:
                    self._activate_through(
                        group_clock, inclusive=True, matched_at_cutoff=frozenset(matched_at_clock)
                    )
                self._activate_through(visible, inclusive=False)
                matched_at_clock.clear()
            group_clock = visible
            latest = {tick.symbol: tick for tick in ticks}
            eligible = frozenset(
                order_id
                for order_id, (symbol, submitted) in self._orders.items()
                if order_id not in self._terminal
                and symbol in latest
                and (current or (received > submitted and latest[symbol].event_at > submitted))
                and (activation := self._plugin.activation_at(order_id)) is not None
                and submitted <= self._require_clock(activation) <= visible
            )
            self._plugin.match_group(group, eligible=eligible)
            self._collect(eligible, visible)
            if current:
                self._last_visible.update(dict.fromkeys(latest, visible))
                matched_at_clock.update(eligible)
            self._last_received = received
        if current:
            if group_clock is not None:
                self._activate_through(
                    group_clock, inclusive=True, matched_at_cutoff=frozenset(matched_at_clock)
                )
            self._activate_through(until, inclusive=True)
        self._at = until
        self._last_cutoff = until

    def reports(self) -> Iterator[ExecutionReport]:
        if self._failed:
            raise GatewayError("checked session failed")
        try:
            self._collect(frozenset(), self._at)
        except Exception:
            self._failed = True
            raise
        while self._reports:
            yield self._reports.popleft()

    @_stop_on_error
    def finish(self) -> None:
        self.advance(until=self._config.window_end)
        remaining = tuple(order_id for order_id in self._orders if order_id not in self._terminal)
        for order_id in remaining:
            if order_id in self._terminal:
                continue
            self._plugin.cancel_checked(
                order_id, reason="window end", cancelled_at=self._config.window_end
            )
            cancellations = self._collect(
                frozenset(), self._config.window_end, cancellation_orders=frozenset({order_id})
            )
            if order_id not in cancellations or not any(
                r.kind == ExecutionReportKind.CANCEL
                and r.order_id == order_id
                and r.reason == "window end"
                for r in self._report_ids.values()
            ):
                raise GatewayError("window cancellation not acknowledged")
        self._closed = True


def open_checked_session(
    name: str,
    *,
    config: CheckedConfig,
    source_factory: Callable[[], CheckedSource],
    plugin_params: Mapping[str, Any],
) -> CheckedSession:
    """Admit capabilities before calling either source or plugin factory."""
    if (
        config.mode != "tick"
        or config.research_mode not in (None, "im-b")
        or config.fill_policy not in ("current_book", "next_fresh_tick")
        or config.resolution not in ("microsecond", "nanosecond")
        or not _clock_matches(config.window_start, config.resolution)
        or not _clock_matches(config.window_end, config.resolution)
        or config.window_start > config.window_end
    ):
        raise GatewayError("unsupported checked session configuration")
    age = config.current_book_max_age_ns
    if config.fill_policy == "current_book":
        if type(age) is not int or age < 0:
            raise GatewayError("current-book fill requires a nonnegative maximum book age in ns")
    elif age is not None:
        raise GatewayError("maximum book age is only supported for current-book fill")
    factory = discover_gateways().get(name)
    if factory is None:
        raise GatewayError("unknown gateway")
    if (
        getattr(factory, "checked_tick_v1", False) is not True
        or getattr(source_factory, "checked_tick_v1", False) is not True
    ):
        raise GatewayError("checked tick capability is unsupported")
    if config.resolution == "nanosecond" and any(
        getattr(participant, "checked_tick_ns_v1", False) is not True
        for participant in (factory, source_factory)
    ):
        raise GatewayError("nanosecond checked tick capability is unsupported")
    params = dict(plugin_params)
    policies = getattr(factory, "checked_tick_fill_policies", None)
    if policies is not None:
        if not isinstance(policies, frozenset) or config.fill_policy not in policies:
            raise GatewayError("checked fill policy is unsupported")
        if {"fill_mode", "current_book_max_age_ns"} & params.keys():
            raise GatewayError("checked fill parameters must come from the session configuration")
        params.update(fill_mode=config.fill_policy, current_book_max_age_ns=age)
    elif config.fill_policy != "next_fresh_tick":
        raise GatewayError("checked fill policy is unsupported")
    plugin = factory(**params)
    if plugin.gateway_id != name:
        raise GatewayError("foreign gateway identity")
    if not all(
        callable(getattr(plugin, method, None))
        for method in (
            "submit_checked",
            "cancel_checked",
            "activation_at",
            "match_group",
            "drain_reports",
        )
    ):
        raise GatewayError("invalid checked plugin")
    if config.fill_policy == "current_book" and not callable(
        getattr(plugin, "match_current", None)
    ):
        raise GatewayError("current-book matching is unavailable")
    source = source_factory()
    return CheckedSession(config, source, cast(CheckedPlugin, plugin))
