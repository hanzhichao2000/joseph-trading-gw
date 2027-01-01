import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from joseph_api.execution import ExecutionReport, ExecutionReportKind, OrderCommand

from joseph_trading_gw.checked import (
    CheckedConfig,
    CheckedSession,
    Tick,
    TickGroup,
    open_checked_session,
)
from joseph_trading_gw.host import GatewayError

T = datetime(2026, 1, 1, 10)


def cmd():
    return OrderCommand(
        order_id="b",
        symbol="B",
        side="BUY",
        offset="OPEN",
        type="MARKET",
        quantity=5,
        as_of=T,
    )


def tick(symbol, n, seq, qty=1, visible=None):
    at = T + timedelta(seconds=n)
    return Tick(
        symbol,
        at,
        at,
        at if visible is None else visible,
        at if visible is None else visible,
        seq,
        str(qty).encode(),
    )


class Source:
    def __init__(self, groups):
        self.groups = list(groups)
        self.read = []

    def next_group(self, *, until):
        if not self.groups or self.groups[0].ticks[0].visible_at > until:
            return None
        group = self.groups.pop(0)
        self.read.append(group)
        return group


class Plugin:
    gateway_id = "fake"

    def __init__(self):
        self.pending = []
        self.calls = []

    def submit_checked(self, command, *, submitted_at):
        self.calls.append(("submit", submitted_at))

    def cancel_checked(self, order_id, *, reason, cancelled_at):
        self.calls.append(("cancel", reason, cancelled_at))
        self.pending.append(
            ExecutionReport(
                report_id="cancel",
                order_id=order_id,
                gateway_id="fake",
                kind=ExecutionReportKind.CANCEL,
                venue_clock=cancelled_at,
                reason=reason,
            )
        )

    def activation_at(self, order_id):
        return T

    def match_group(self, group, *, eligible):
        self.calls.append(("match", group, eligible))
        if "b" in eligible:
            last = next(t for t in reversed(group.ticks) if t.symbol == "B")
            qty = int(last.payload)
            self.pending.append(
                ExecutionReport(
                    report_id=f"fill{last.sequence}",
                    order_id="b",
                    gateway_id="fake",
                    kind=ExecutionReportKind.FILL,
                    venue_clock=last.visible_at,
                    quantity=qty,
                    price=101,
                    trading_day=T.date(),
                )
            )

    def drain_reports(self):
        pending, self.pending = self.pending, []
        return iter(pending)


def make(monkeypatch, groups, end=5):
    source = Source(groups)
    plugin = Plugin()

    def source_factory():
        return source

    def factory(**kwargs):
        return plugin

    source_factory.checked_tick_v1 = True
    factory.checked_tick_v1 = True
    monkeypatch.setattr("joseph_trading_gw.checked.discover_gateways", lambda: {"fake": factory})
    config = CheckedConfig("tick", "next_fresh_tick", "microsecond", T, T + timedelta(seconds=end))
    return (
        open_checked_session(
            "fake", config=config, source_factory=source_factory, plugin_params={}
        ),
        source,
        plugin,
    )


def test_partial_requires_new_same_symbol_and_end_bound(monkeypatch):
    groups = [
        TickGroup((tick("B", 0, 1),)),
        TickGroup((tick("A", 2, 2),)),
        TickGroup((tick("B", 3, 3, 5), tick("B", 3, 4, 2))),
        TickGroup((tick("A", 4, 5),)),
        TickGroup((tick("B", 6, 6, 3),)),
    ]
    session, source, plugin = make(monkeypatch, groups)
    session.submit(cmd(), submitted_at=T)
    session.advance(until=T + timedelta(seconds=4))
    assert [r.quantity for r in session.reports()] == [2]
    assert plugin.calls[-1][2] == frozenset()
    grouped = [call for call in plugin.calls if call[0] == "match" and len(call[1].ticks) == 2]
    assert len(grouped) == 1 and grouped[0][1].ticks[-1].sequence == 4
    reads = len(source.read)
    assert list(session.reports()) == [] and len(source.read) == reads
    session.finish()
    assert [r.reason for r in session.reports()] == ["window end"]
    assert len(source.groups) == 1 and source.groups[0].ticks[0].sequence == 6


def test_reject_unsupported_before_open(monkeypatch):
    called = []
    monkeypatch.setattr("joseph_trading_gw.checked.discover_gateways", dict)
    for mode, resolution in [("mixed", "microsecond"), ("tick", "nanosecond")]:
        with pytest.raises(GatewayError):
            open_checked_session(
                "fake",
                config=CheckedConfig(mode, "next_fresh_tick", resolution, T, T),
                source_factory=lambda: called.append(1),
                plugin_params={},
            )
    assert called == []


def test_visible_time_and_stale_event(monkeypatch):
    late = Tick(
        "B",
        T + timedelta(milliseconds=600),
        T + timedelta(seconds=2),
        T + timedelta(seconds=2),
        T + timedelta(seconds=2),
        1,
        b"2",
    )
    session, source, _ = make(monkeypatch, [TickGroup((late,))])
    session.submit(cmd(), submitted_at=T)
    session.advance(until=T + timedelta(seconds=1))
    assert not source.read and list(session.reports()) == []
    session.advance(until=T + timedelta(seconds=2))
    assert [r.quantity for r in session.reports()] == [2]


def test_split_availability_rejected(monkeypatch):
    a = tick("B", 3, 1)
    b = tick("B", 3, 2, visible=T + timedelta(seconds=4))
    session, _, _ = make(monkeypatch, [TickGroup((a, b))])
    with pytest.raises(GatewayError, match="split"):
        session.advance(until=T + timedelta(seconds=4))


def test_cancel_then_new_fill_stops_session(monkeypatch):
    session, _, plugin = make(monkeypatch, [TickGroup((tick("B", 3, 1, 1),))])
    session.submit(cmd(), submitted_at=T)
    session.advance(until=T + timedelta(seconds=5))
    session.cancel("b")
    plugin.pending.append(
        ExecutionReport(
            report_id="late-fill",
            order_id="b",
            gateway_id="fake",
            kind=ExecutionReportKind.FILL,
            venue_clock=T + timedelta(seconds=5),
            quantity=1,
            price=101,
            trading_day=T.date(),
        )
    )
    with pytest.raises(GatewayError, match="after terminal"):
        list(session.reports())
    with pytest.raises(GatewayError, match="failed"):
        list(session.reports())


def test_stale_event_and_inactive_order_do_not_fill(monkeypatch):
    stale = Tick(
        "B",
        T - timedelta(seconds=1),
        T + timedelta(seconds=1),
        T + timedelta(seconds=1),
        T + timedelta(seconds=1),
        1,
        b"2",
    )
    session, _, plugin = make(monkeypatch, [TickGroup((stale,)), TickGroup((tick("B", 2, 2, 2),))])
    session.submit(cmd(), submitted_at=T)
    plugin.activation_at = lambda order_id: T + timedelta(seconds=3)
    session.advance(until=T + timedelta(seconds=2))
    assert list(session.reports()) == []
    assert all(call[2] == frozenset() for call in plugin.calls if call[0] == "match")


def test_late_fresh_quote_cannot_be_seen_by_intermediate_clock(monkeypatch):
    submitted = T + timedelta(milliseconds=500)
    late = Tick(
        "B",
        T + timedelta(milliseconds=600),
        T + timedelta(seconds=2),
        T + timedelta(seconds=2),
        T + timedelta(seconds=2),
        1,
        b"2",
    )
    session, source, plugin = make(monkeypatch, [TickGroup((late,))])
    session.advance(until=submitted)
    session.submit(cmd(), submitted_at=submitted)
    plugin.activation_at = lambda order_id: submitted
    session.advance(until=T + timedelta(seconds=1))
    assert not source.read and list(session.reports()) == []
    session.advance(until=T + timedelta(seconds=2))
    assert [r.quantity for r in session.reports()] == [2]


@pytest.mark.parametrize(("activation_s", "expected"), [(3, [2]), (4, [2]), (5, [])])
def test_activation_at_group_visible_boundary(monkeypatch, activation_s, expected):
    visible = T + timedelta(seconds=4)
    group = TickGroup((tick("B", 2, 1, 2, visible=visible),))
    session, _, plugin = make(monkeypatch, [group])
    session.submit(cmd(), submitted_at=T)
    plugin.activation_at = lambda order_id: T + timedelta(seconds=activation_s)
    session.advance(until=visible)
    assert [r.quantity for r in session.reports()] == expected


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ((1, -1), []),
        ((-1, 1), [2]),
    ],
)
def test_eligibility_and_matching_use_last_row_for_each_contract(monkeypatch, events, expected):
    receipt = T + timedelta(seconds=2)
    ticks = (
        Tick("B", T + timedelta(seconds=events[0]), receipt, receipt, receipt, 1, b"5"),
        Tick("B", T + timedelta(seconds=events[1]), receipt, receipt, receipt, 2, b"2"),
        Tick("A", receipt, receipt, receipt, receipt, 3, b"99"),
    )
    session, _, plugin = make(monkeypatch, [TickGroup(ticks)])
    session.submit(cmd(), submitted_at=T)
    session.advance(until=receipt)
    assert [r.quantity for r in session.reports()] == expected
    assert plugin.calls[-1][1].ticks == ticks


def test_missing_activation_capability_rejected_before_source_open(monkeypatch):
    opened = []

    class MissingActivation:
        gateway_id = "fake"
        submit_checked = cancel_checked = match_group = drain_reports = lambda *args, **kwargs: None

    def factory(**kwargs):
        return MissingActivation()

    def source_factory():
        opened.append(True)
        return Source([])

    factory.checked_tick_v1 = source_factory.checked_tick_v1 = True
    monkeypatch.setattr("joseph_trading_gw.checked.discover_gateways", lambda: {"fake": factory})
    with pytest.raises(GatewayError, match="invalid checked plugin"):
        open_checked_session(
            "fake",
            config=CheckedConfig("tick", "next_fresh_tick", "microsecond", T, T),
            source_factory=source_factory,
            plugin_params={},
        )
    assert opened == []


@pytest.mark.parametrize("last_tick, cancel_at", [(None, 2), (1, 4)])
def test_cancel_uses_actual_clock_after_empty_or_last_market(monkeypatch, last_tick, cancel_at):
    groups = [] if last_tick is None else [TickGroup((tick("A", last_tick, 1),))]
    session, source, plugin = make(monkeypatch, groups)
    session.submit(cmd(), submitted_at=T)
    when = T + timedelta(seconds=cancel_at)
    session.advance(until=when)
    session.cancel("b")
    reports = list(session.reports())
    assert [(r.kind, r.venue_clock, r.reason) for r in reports] == [
        (ExecutionReportKind.CANCEL, when, "requested")
    ]
    assert plugin.calls[-1] == ("cancel", "requested", when)
    assert not source.groups


def test_window_cancel_uses_end_after_partial_fill(monkeypatch):
    session, _, plugin = make(monkeypatch, [TickGroup((tick("B", 3, 1, 2),))])
    session.submit(cmd(), submitted_at=T)
    session.finish()
    reports = list(session.reports())
    assert [(r.kind, r.quantity, r.venue_clock) for r in reports] == [
        (ExecutionReportKind.FILL, 2, T + timedelta(seconds=3)),
        (ExecutionReportKind.CANCEL, None, T + timedelta(seconds=5)),
    ]
    assert plugin.calls[-1] == ("cancel", "window end", T + timedelta(seconds=5))


def test_partial_fill_with_terminal_flag_fails_closed(monkeypatch):
    session, _, plugin = make(monkeypatch, [TickGroup((tick("B", 3, 1, 2),))])
    session.submit(cmd(), submitted_at=T)

    def match(group, *, eligible):
        assert eligible == frozenset({"b"})
        plugin.pending.append(
            ExecutionReport(
                report_id="partial-terminal",
                order_id="b",
                gateway_id="fake",
                kind=ExecutionReportKind.FILL,
                venue_clock=group.ticks[0].visible_at,
                quantity=2,
                price=101,
                trading_day=T.date(),
                terminal=True,
            )
        )

    plugin.match_group = match
    with pytest.raises(GatewayError, match="remainder disposition"):
        session.advance(until=T + timedelta(seconds=3))
    with pytest.raises(GatewayError, match="failed"):
        list(session.reports())
    with pytest.raises(GatewayError, match="failed"):
        session.finish()


@pytest.mark.parametrize("window", [False, True])
def test_new_cancel_report_cannot_precede_synchronous_request(monkeypatch, window):
    session, _, plugin = make(monkeypatch, [])
    session.submit(cmd(), submitted_at=T)

    def cancel(order_id, *, reason, cancelled_at):
        plugin.pending.append(
            ExecutionReport(
                report_id="early",
                order_id=order_id,
                gateway_id="fake",
                kind=ExecutionReportKind.CANCEL,
                venue_clock=T + timedelta(seconds=1),
                reason=reason,
            )
        )

    plugin.cancel_checked = cancel
    if not window:
        session.advance(until=T + timedelta(seconds=4))
    with pytest.raises(GatewayError, match="cancellation report clock"):
        session.finish() if window else session.cancel("b")
    with pytest.raises(GatewayError, match="failed"):
        list(session.reports())


def test_old_exact_duplicate_during_cancel_preserves_prior_clock(monkeypatch):
    session, _, plugin = make(monkeypatch, [])
    session.submit(cmd(), submitted_at=T)
    old = ExecutionReport(
        report_id="r",
        order_id="b",
        gateway_id="fake",
        kind=ExecutionReportKind.RECEIVED,
        venue_clock=T,
    )
    plugin.pending.append(old)
    assert list(session.reports()) == [old]
    session.advance(until=T + timedelta(seconds=2))
    placed = ExecutionReport(
        report_id="p",
        order_id="b",
        gateway_id="fake",
        kind=ExecutionReportKind.PLACED,
        venue_clock=T + timedelta(seconds=2),
    )
    plugin.pending.append(placed)
    assert list(session.reports()) == [placed]
    session.advance(until=T + timedelta(seconds=4))
    original_cancel = plugin.cancel_checked

    def cancel(order_id, *, reason, cancelled_at):
        plugin.pending.append(old)
        original_cancel(order_id, reason=reason, cancelled_at=cancelled_at)

    plugin.cancel_checked = cancel
    session.cancel("b")
    reports = list(session.reports())
    assert reports[0] == old
    assert reports[1].kind == ExecutionReportKind.CANCEL
    assert reports[1].venue_clock == T + timedelta(seconds=4)


def test_unsolicited_cancel_keeps_own_time_and_is_not_recancelled(monkeypatch):
    session, _, plugin = make(monkeypatch, [TickGroup((tick("A", 1, 1),))])
    session.submit(cmd(), submitted_at=T)
    unsolicited = ExecutionReport(
        report_id="venue-cancel",
        order_id="b",
        gateway_id="fake",
        kind=ExecutionReportKind.CANCEL,
        venue_clock=T + timedelta(seconds=1),
        reason="venue",
    )
    plugin.match_group = lambda group, *, eligible: plugin.pending.append(unsolicited)
    session.advance(until=T + timedelta(seconds=4))
    session.cancel("b")
    session.finish()
    assert list(session.reports()) == [unsolicited]
    assert not any(call[0] == "cancel" for call in plugin.calls)


@pytest.mark.parametrize("seed", ["0", "1", "4242"])
def test_window_cancellation_order_is_stable_across_processes(seed):
    script = r"""
import json, runpy
from datetime import timedelta
from joseph_api.execution import ExecutionReport, ExecutionReportKind
from joseph_trading_gw.checked import CheckedConfig, CheckedSession
v = runpy.run_path("tests/test_checked.py")
T, Source, Plugin, cmd = v["T"], v["Source"], v["Plugin"], v["cmd"]
p = Plugin()
def cancel(order_id, *, reason, cancelled_at):
    report = ExecutionReport(report_id="cancel-" + order_id, order_id=order_id,
        gateway_id="fake", kind=ExecutionReportKind.CANCEL, venue_clock=cancelled_at, reason=reason)
    p.pending.extend((report, report))
p.cancel_checked = cancel
s = CheckedSession(CheckedConfig("tick", "next_fresh_tick", "microsecond", T, T + timedelta(seconds=5)), Source([]), p)
for oid, symbol in (("A-1", "A"), ("B-2", "B"), ("A-3", "A")):
    s.submit(cmd().model_copy(update={"order_id": oid, "symbol": symbol}), submitted_at=T)
s.finish()
print(json.dumps([r.order_id for r in s.reports()]))
"""
    env = os.environ.copy()
    env["PYTHONHASHSEED"] = seed
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(result.stdout) == ["A-1", "A-1", "B-2", "B-2", "A-3", "A-3"]


def test_window_skips_order_terminated_by_earlier_cancellation(monkeypatch):
    session, _, plugin = make(monkeypatch, [])
    for order_id in ("a", "b", "c"):
        session.submit(cmd().model_copy(update={"order_id": order_id}), submitted_at=T)

    def cancel(order_id, *, reason, cancelled_at):
        plugin.calls.append(("cancel", order_id))
        ids = ("a", "b") if order_id == "a" else (order_id,)
        for oid in ids:
            plugin.pending.append(
                ExecutionReport(
                    report_id="cancel-" + oid,
                    order_id=oid,
                    gateway_id="fake",
                    kind=ExecutionReportKind.CANCEL,
                    venue_clock=cancelled_at,
                    reason=reason,
                )
            )

    plugin.cancel_checked = cancel
    session.finish()
    assert [c[1] for c in plugin.calls if c[0] == "cancel"] == ["a", "c"]
    assert [r.order_id for r in session.reports()] == ["a", "b", "c"]


def test_foreign_clock_rejected_before_source_open_and_matching(monkeypatch):
    class ForeignClock(datetime):
        nanosecond = 789

    foreign = ForeignClock(2026, 1, 1, 10)
    monkeypatch.setattr(
        "joseph_trading_gw.checked.discover_gateways", lambda: pytest.fail("discovery")
    )
    with pytest.raises(GatewayError, match="configuration"):
        open_checked_session(
            "fake",
            config=CheckedConfig("tick", "next_fresh_tick", "microsecond", foreign, T),
            source_factory=lambda: pytest.fail("source opened"),
            plugin_params={},
        )
    group = TickGroup((Tick("B", foreign, T, T, T, 1, b"1"),))
    session, _, plugin = make(monkeypatch, [group])
    with pytest.raises(GatewayError, match="resolution"):
        session.advance(until=T)
    assert plugin.calls == []


class BookPlugin(Plugin):
    def __init__(self, activation):
        super().__init__()
        self.activation = activation
        self.remaining = {}
        self.size = 0

    def activation_at(self, order_id):
        return T if order_id == "resting" else self.activation

    def submit_checked(self, command, *, submitted_at):
        self.remaining[command.order_id] = command.quantity

    def match_group(self, group, *, eligible):
        last = group.ticks[-1]
        self.size = int(last.payload)
        self.match_current(at=last.visible_at, eligible=eligible)

    def match_current(self, *, at, eligible):
        for order_id in self.remaining:
            if order_id not in eligible or not self.size:
                continue
            quantity = min(self.remaining[order_id], self.size)
            self.remaining[order_id] -= quantity
            self.size -= quantity
            self.pending.append(
                ExecutionReport(
                    report_id=f"{order_id}-{self.remaining[order_id]}",
                    order_id=order_id,
                    gateway_id=self.gateway_id,
                    kind=ExecutionReportKind.FILL,
                    venue_clock=at,
                    quantity=quantity,
                    price=101,
                    trading_day=at.date(),
                )
            )


@pytest.mark.parametrize(
    "policy,resting,last_size,expected",
    [
        ("current_book", 0, 1, [("b", 1)]),
        ("current_book", 6, 3, [("resting", 5), ("resting", 1), ("b", 2)]),
        ("next_fresh_tick", 0, 1, [("b", 5)]),
    ],
)
@pytest.mark.parametrize("end_s", [3, 4])
def test_delayed_activation_with_two_receipts_at_one_visible_clock(
    policy, resting, last_size, expected, end_s
):
    at = T + timedelta(seconds=3)
    end = T + timedelta(seconds=end_s)
    source = Source(
        [
            TickGroup((tick("B", 1, 1, 5, visible=at),)),
            TickGroup((tick("B", 2, 2, last_size, visible=at),)),
            TickGroup((tick("B", 4, 3, 0),)),
        ]
    )
    config = CheckedConfig(
        "tick", policy, "microsecond", T, end, 0 if policy == "current_book" else None
    )
    session = CheckedSession(config, source, BookPlugin(at))
    session.advance(until=T)
    order = cmd().model_copy(update={"type": "LIMIT", "price": 101})
    if resting:
        session.submit(
            order.model_copy(update={"order_id": "resting", "quantity": resting}), submitted_at=T
        )
    session.submit(order, submitted_at=T)
    session.advance_before(before=at)
    assert not source.read and not list(session.reports())
    session.advance(until=end)
    assert [(r.order_id, r.quantity, r.venue_clock) for r in session.reports()] == [
        (order_id, quantity, at) for order_id, quantity in expected
    ]
    session.advance(until=end)
    assert not list(session.reports())


@pytest.mark.parametrize("policy", ["current_book", "next_fresh_tick"])
@pytest.mark.parametrize("resolution", ["microsecond", "nanosecond"])
def test_adjacent_groups_respect_fill_policy(monkeypatch, policy, resolution):
    if resolution == "nanosecond":
        exact = pytest.importorskip("joseph_api.clock").EpochNanosecond
        first = exact.parse("2026-01-01T10:00:00.123456789Z")
        second = exact(first.epoch_ns + 1)
    else:
        first = T.replace(microsecond=123456)
        second = first + timedelta(microseconds=1)
    source = Source(
        [
            TickGroup((Tick("B", at, at, at, at, seq, b"1"),))
            for seq, at in enumerate((first, second))
        ]
    )
    plugin = BookPlugin(first)

    def source_factory():
        return source

    def factory(**kwargs):
        return plugin

    source_factory.checked_tick_v1 = factory.checked_tick_v1 = True
    source_factory.checked_tick_ns_v1 = factory.checked_tick_ns_v1 = True
    factory.checked_tick_fill_policies = frozenset({"next_fresh_tick", "current_book"})
    monkeypatch.setattr("joseph_trading_gw.checked.discover_gateways", lambda: {"fake": factory})
    config = CheckedConfig(
        "tick", policy, resolution, first, second, 0 if policy == "current_book" else None
    )
    session = open_checked_session(
        "fake", config=config, source_factory=source_factory, plugin_params={}
    )
    session.advance(until=first)
    session.submit(cmd().model_copy(update={"as_of": first}), submitted_at=first)
    session.advance_before(before=second)
    session.advance(until=first)
    assert [r.venue_clock for r in session.reports()] == (
        [first] if policy == "current_book" else []
    )
    assert len(source.read) == 1
    session.advance(until=second)
    assert [r.venue_clock for r in session.reports()] == [second]
    assert len(source.read) == 2
