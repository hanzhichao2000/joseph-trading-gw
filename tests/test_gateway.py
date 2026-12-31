from datetime import date, datetime, timedelta
from importlib.metadata import EntryPoint

import pytest
from joseph_api.execution import ExecutionReport, ExecutionReportKind, OrderCommand

import joseph_trading_gw
from joseph_trading_gw import GatewayError, GatewayPlugin, GatewaySession, open_session

NOW = datetime(2026, 1, 1)


def command(order_id="one", after=()):
    return OrderCommand(
        order_id=order_id,
        symbol="ABC",
        side="BUY",
        offset="OPEN",
        type="MARKET",
        quantity=1,
        as_of=NOW,
        after=after,
    )


def report(
    order_id="one", report_id="r1", kind=ExecutionReportKind.RECEIVED, gateway_id="fake", clock=NOW
):
    fill = (
        {"price": 1, "quantity": 1, "trading_day": date(2026, 1, 1)}
        if kind == ExecutionReportKind.FILL
        else {}
    )
    return ExecutionReport(
        order_id=order_id,
        report_id=report_id,
        kind=kind,
        gateway_id=gateway_id,
        venue_clock=clock,
        **fill,
    )


class FakePlugin:
    gateway_id = "fake"

    def __init__(self):
        self.commands = []
        self.cancellations = []
        self.pending = []

    def submit(self, value):
        self.commands.append(value)

    def cancel(self, order_id):
        self.cancellations.append(order_id)

    def poll(self):
        yield from self.pending
        self.pending.clear()


@pytest.fixture
def setup(monkeypatch):
    plugin = FakePlugin()
    monkeypatch.setattr(
        "joseph_trading_gw.host.entry_points",
        lambda **kwargs: [
            EntryPoint(name="fake", value="tests.test_gateway:factory", group=kwargs["group"])
        ],
    )
    monkeypatch.setattr(EntryPoint, "load", lambda self: lambda **inputs: plugin)
    return plugin, open_session("fake")


def test_exports():
    assert all(hasattr(joseph_trading_gw, name) for name in joseph_trading_gw.__all__)


def test_unconfigured_factory_has_no_parameters(setup):
    assert joseph_trading_gw.validate_gateway_params("fake", {}) == {}
    with pytest.raises(GatewayError, match="unsupported"):
        joseph_trading_gw.validate_gateway_params("fake", {"setting": 1})
    with pytest.raises(GatewayError, match="unknown gateway"):
        joseph_trading_gw.validate_gateway_params("missing", {})
    assert joseph_trading_gw.validate_gateway_execution("fake", {}, bar_class=None) == {}


def test_discovery_and_dispatch(setup):
    plugin, session = setup
    assert isinstance(plugin, GatewayPlugin)
    assert isinstance(session, GatewaySession)
    cmd = command()
    assert session.submit(cmd) is None
    assert plugin.commands == [cmd]
    plugin.pending.extend(
        [
            report(),
            report(report_id="r2", kind=ExecutionReportKind.PLACED),
            report(report_id="r3", kind=ExecutionReportKind.FILL),
        ]
    )
    assert [r.kind for r in session.reports()] == [
        ExecutionReportKind.RECEIVED,
        ExecutionReportKind.PLACED,
        ExecutionReportKind.FILL,
    ]
    session.cancel("one")
    assert plugin.cancellations == ["one"]


def test_unknown_name(monkeypatch):
    monkeypatch.setattr("joseph_trading_gw.host.entry_points", lambda **kwargs: [])
    with pytest.raises(GatewayError, match="missing.*installed"):
        open_session("missing")


def test_invalid_plugin(monkeypatch):
    monkeypatch.setattr(
        "joseph_trading_gw.host.discover_gateways", lambda: {"bad": lambda **kwargs: object()}
    )
    with pytest.raises(GatewayError, match="bad"):
        open_session("bad")


def test_unknown_dependency_and_cancel(setup):
    plugin, session = setup
    with pytest.raises(GatewayError, match="missing"):
        session.submit(command(after=("missing",)))
    assert not plugin.commands
    with pytest.raises(GatewayError, match="missing"):
        session.cancel("missing")
    session.submit(command())
    session.submit(command("two", after=("one",)))


def test_unknown_report(setup):
    plugin, session = setup
    plugin.pending.append(report(order_id="missing", report_id="bad-report"))
    with pytest.raises(GatewayError, match="bad-report"):
        list(session.reports())


def test_foreign_gateway(setup):
    plugin, session = setup
    session.submit(command())
    plugin.pending.append(report(gateway_id="foreign"))
    with pytest.raises(GatewayError, match="foreign"):
        list(session.reports())


def test_clock_per_order(setup):
    plugin, session = setup
    session.submit(command())
    session.submit(command("two"))
    plugin.pending.extend(
        [report(clock=NOW + timedelta(seconds=1)), report(order_id="two"), report(clock=NOW)]
    )
    with pytest.raises(GatewayError, match="clock"):
        list(session.reports())


def test_duplicate_and_fill_after_cancel_pass_unchanged(setup):
    plugin, session = setup
    session.submit(command())
    cancel = report(kind=ExecutionReportKind.CANCEL)
    fill = report(report_id="r2", kind=ExecutionReportKind.FILL)
    plugin.pending.extend([cancel, cancel, fill])
    result = list(session.reports())
    assert result == [cancel, cancel, fill]
    assert result[0] is result[1] is cancel


def test_factory_inputs(monkeypatch):
    values = {}

    def factory(**kwargs):
        values.update(kwargs)
        return FakePlugin()

    monkeypatch.setattr("joseph_trading_gw.host.discover_gateways", lambda: {"fake": factory})
    open_session("fake", feed=123)
    assert values == {"feed": 123}


def test_duplicate_order_id_is_refused_before_the_plugin_sees_it(setup):
    plugin, session = setup
    session.submit(command())
    with pytest.raises(GatewayError, match="duplicate order"):
        session.submit(command())
    assert len(plugin.commands) == 1


def test_duplicate_entry_point_name_fails(monkeypatch):
    from joseph_trading_gw import GATEWAY_ENTRY_POINT_GROUP, discover_gateways

    entry = EntryPoint(
        name="fake", value="tests.test_gateway:factory", group=GATEWAY_ENTRY_POINT_GROUP
    )
    monkeypatch.setattr("joseph_trading_gw.host.entry_points", lambda **kwargs: [entry, entry])
    with pytest.raises(GatewayError, match="duplicate gateway"):
        discover_gateways()


def test_a_first_report_before_the_commands_clock_is_refused(setup):
    plugin, session = setup
    session.submit(command())
    early = report()
    early = early.model_copy(update={"venue_clock": early.venue_clock - timedelta(minutes=1)})
    plugin.pending.append(early)
    with pytest.raises(GatewayError, match="backwards venue clock"):
        list(session.reports())


def test_session_rejects_plugin_identity_different_from_registration(monkeypatch):
    plugin = FakePlugin()
    plugin.gateway_id = "other"
    monkeypatch.setattr(
        "joseph_trading_gw.host.discover_gateways", lambda: {"fake": lambda: plugin}
    )
    with pytest.raises(GatewayError, match="gateway.*fake.*other"):
        open_session("fake")


def test_reports_use_registered_identity_even_if_plugin_identity_changes(setup):
    plugin, session = setup
    session.submit(command())
    plugin.gateway_id = "other"
    plugin.pending.append(report(gateway_id="other"))
    with pytest.raises(GatewayError, match="foreign gateway"):
        list(session.reports())


def test_fill_economics_is_optional_for_plugins(setup):
    _, session = setup
    assert session.bind_fill_economics(lambda **kwargs: 0) is False
    assert session.bind_fill_economics(None) is False
    assert session.supports_purchase_review() is False
    assert session.supports_purchase_budget() is False


def test_estimation_snapshot_is_explicitly_unsupported(setup):
    _, session = setup
    with pytest.raises(GatewayError, match="estimation snapshot"):
        session.snapshot_estimates(symbols=frozenset({"ABC"}), trading_day=NOW.date(), at=NOW)


def test_estimation_snapshot_delegates_to_the_attached_plugin(setup):
    plugin, session = setup

    class Snapshot:
        def estimate_price(self, side, mark):
            return mark

        def cost(self, symbol, at):
            return symbol

        def estimate_fee(self, config, at, price, quantity):
            return 0.0

    captured = {}

    def create(**kwargs):
        captured.update(kwargs)
        return Snapshot()

    plugin.snapshot_estimates = create
    result = session.snapshot_estimates(symbols=frozenset({"ABC"}), trading_day=NOW.date(), at=NOW)

    assert isinstance(result, joseph_trading_gw.EstimationSnapshot)
    assert captured == {
        "symbols": frozenset({"ABC"}),
        "trading_day": NOW.date(),
        "at": NOW,
    }


def test_snapshot_extension_preserves_legacy_session_protocol():
    class LegacySession:
        def submit(self, command):
            pass

        def cancel(self, order_id):
            pass

        def reports(self):
            return iter(())

        def bind_fill_economics(self, resolver):
            return False

        def estimate_opening_fee(self, **kwargs):
            return None

    legacy = LegacySession()
    assert isinstance(legacy, GatewaySession)
    assert not isinstance(legacy, joseph_trading_gw.EstimationSnapshotSession)


@pytest.mark.parametrize("capability", [None, False, 1, "true", True])
def test_opening_execution_requires_explicit_support(monkeypatch, capability):
    class PointGateway:
        @staticmethod
        def validate_params(params):
            return dict(params, accepts_opening_capacity=capability)

        @staticmethod
        def validate_execution(params, *, bar_class):
            return dict(params, bar_class=bar_class)

    monkeypatch.setattr("joseph_trading_gw.host.discover_gateways", lambda: {"point": PointGateway})
    validate = joseph_trading_gw.validate_gateway_execution
    params = {"fill_timing": "next_open", "participation": 0.5}
    if capability is True:
        assert validate("point", params, bar_class="opening_point") == dict(
            params, bar_class="opening_point"
        )
    else:
        with pytest.raises(GatewayError, match="opening capacity"):
            validate("point", params, bar_class="opening_point")
    for context in (None, "daily", "minute", "opening_point"):
        with pytest.raises(GatewayError):
            validate("point", dict(params, bar_class="opening_point"), bar_class=context)
    with pytest.raises(GatewayError):
        validate("point", dict(params, accepts_opening_capacity=True), bar_class="opening_point")


@pytest.mark.parametrize("rate", [True, None, 0, -0.2, 1.1, float("inf"), float("nan"), "0.5"])
def test_opening_rate_cannot_be_delegated_to_a_permissive_plugin(monkeypatch, rate):
    monkeypatch.setattr("joseph_trading_gw.host.discover_gateways", lambda: {"point": _LoosePoint})
    settings = {"fill_timing": "next_open", "participation": rate}
    with pytest.raises(GatewayError, match="participation"):
        joseph_trading_gw.resolve_gateway_execution(
            _LoosePoint, settings, bar_class="daily", observation="open"
        )
    with pytest.raises(GatewayError, match="participation"):
        joseph_trading_gw.validate_gateway_execution("point", settings, bar_class="opening_point")


class _LoosePoint:
    @staticmethod
    def validate_params(params):
        return dict(params, accepts_opening_capacity=True)

    @staticmethod
    def validate_execution(params, *, bar_class):
        return dict(params, bar_class="opening_point")


def test_factory_and_registered_execution_agree_on_observation_role(monkeypatch):
    monkeypatch.setattr("joseph_trading_gw.host.discover_gateways", lambda: {"point": _LoosePoint})
    params = {"fill_timing": "next_open", "participation": 0.5}
    bind = joseph_trading_gw.resolve_gateway_execution
    validate = joseph_trading_gw.validate_gateway_execution
    for kind in ("minute", "daily", None):
        with pytest.raises(GatewayError):
            bind(_LoosePoint, params, bar_class=kind)
        with pytest.raises(GatewayError):
            validate("point", params, bar_class=kind)
    with pytest.raises(ValueError):
        bind(_LoosePoint, params, bar_class="minute", observation="open")
    resolved = bind(_LoosePoint, params, bar_class="daily", observation="open")
    assert resolved.effective["accepts_opening_capacity"] is True
    assert resolved.params == validate("point", params, bar_class="daily", observation="open")
    assert resolved.params == validate("point", params, bar_class="opening_point")
    assert "bar_class" not in params


def test_execution_validation_preserves_legacy_plugin_parameters(monkeypatch):
    class Legacy:
        @staticmethod
        def validate_params(params):
            if params.get("limit") != 3:
                raise ValueError("invalid limit")
            return params

    monkeypatch.setattr("joseph_trading_gw.host.discover_gateways", lambda: {"legacy": Legacy})
    original = {"limit": 3}
    result = joseph_trading_gw.validate_gateway_execution("legacy", original, bar_class=None)
    with pytest.raises(GatewayError, match="opening execution"):
        joseph_trading_gw.validate_gateway_execution("legacy", original, bar_class="opening_point")
    assert result == original
    assert result is not original
    result["limit"] = 4
    assert original == {"limit": 3}


@pytest.mark.parametrize("result", [None, [], "invalid"])
def test_execution_hook_rejects_non_mapping_result(monkeypatch, result):
    class Invalid:
        @staticmethod
        def validate_params(params):
            return params

        @staticmethod
        def validate_execution(params, *, bar_class):
            return result

    monkeypatch.setattr("joseph_trading_gw.host.discover_gateways", lambda: {"invalid": Invalid})
    with pytest.raises(GatewayError, match="invalid execution validation result"):
        joseph_trading_gw.validate_gateway_execution("invalid", {}, bar_class=None)


def test_execution_hook_result_is_revalidated(monkeypatch):
    class Invalid:
        @staticmethod
        def validate_params(params):
            if params.get("limit") != 3:
                raise ValueError("invalid limit")
            return params

        @staticmethod
        def validate_execution(params, *, bar_class):
            return {"limit": 4}

    monkeypatch.setattr("joseph_trading_gw.host.discover_gateways", lambda: {"invalid": Invalid})
    with pytest.raises(ValueError, match="invalid limit"):
        joseph_trading_gw.validate_gateway_execution("invalid", {"limit": 3}, bar_class="daily")


def test_optional_linked_open_host_dispatch_is_atomic(setup):
    from decimal import Decimal

    plugin, session = setup
    assert session.supports_linked_open() is False
    sell = command("sell").model_copy(update={"side": "SELL", "offset": "CLOSE"})
    buy = command("buy").model_copy(update={"symbol": "OTHER"})
    with pytest.raises(GatewayError, match="unsupported"):
        session.submit_linked_open(sell, buy, account_id="one", available_cash=Decimal(0))
    plugin.supports_linked_open = lambda: True
    calls = []
    plugin.submit_linked_open = lambda *args, **kwargs: calls.append((args, kwargs))
    session.submit_linked_open(sell, buy, account_id="one", available_cash=Decimal(0))
    assert len(calls) == 1
    plugin.pending.extend([report(order_id="sell"), report(order_id="buy", report_id="r2")])
    assert [r.order_id for r in session.reports()] == ["sell", "buy"]
    with pytest.raises(GatewayError, match="duplicate"):
        session.submit_linked_open(sell, buy, account_id="one", available_cash=Decimal(0))


def test_same_zone_reports_compare_instants(setup):
    from zoneinfo import ZoneInfo

    plugin, session = setup
    at = datetime(2026, 11, 1, 1, 10, tzinfo=ZoneInfo("America/New_York"), fold=1)
    session.submit(command().model_copy(update={"as_of": at}))
    plugin.pending.append(report(clock=at.replace(minute=40, fold=0)))
    with pytest.raises(GatewayError, match="backwards venue clock"):
        list(session.reports())


@pytest.mark.parametrize("hook", [False, True])
@pytest.mark.parametrize(
    "change",
    [
        {"bar_class": "opening_point"},
        {"accepts_opening_capacity": True},
        {"fill_timing": "next_close"},
    ],
)
def test_minute_binding_cannot_be_rewritten(monkeypatch, hook, change):
    class Plugin:
        @staticmethod
        def validate_params(params):
            return params if hook else params | change

    if hook:
        Plugin.validate_execution = staticmethod(lambda params, *, bar_class: params | change)
    monkeypatch.setattr("joseph_trading_gw.host.discover_gateways", lambda: {"test": Plugin})
    params = {"fill_timing": "next_open"}
    with pytest.raises(GatewayError):
        joseph_trading_gw.validate_gateway_execution("test", params, bar_class="minute")
    with pytest.raises(GatewayError):
        joseph_trading_gw.resolve_gateway_execution(Plugin, params, bar_class="minute")


@pytest.mark.parametrize("drop", ["hook", "effective", "legacy"])
def test_explicit_timing_must_survive_resolution(monkeypatch, drop):
    class Plugin:
        @staticmethod
        def validate_params(params):
            if drop != "hook":
                params.pop("fill_timing", None)
            return params

    if drop != "legacy":

        def validate(params, *, bar_class):
            if drop == "hook":
                params.pop("fill_timing", None)
            return params

        Plugin.validate_execution = staticmethod(validate)

    monkeypatch.setattr("joseph_trading_gw.host.discover_gateways", lambda: {"test": Plugin})
    params = {"fill_timing": "next_open"}
    with pytest.raises(GatewayError, match="timing"):
        joseph_trading_gw.validate_gateway_execution("test", params, bar_class="minute")
    with pytest.raises(GatewayError, match="timing"):
        joseph_trading_gw.resolve_gateway_execution(Plugin, params, bar_class="minute")
    assert params == {"fill_timing": "next_open"}


@pytest.mark.parametrize(("result", "expected"), [(True, True), (False, False), (1, False)])
def test_purchase_budget_capability_requires_explicit_true(setup, result, expected):
    plugin, session = setup
    plugin.supports_purchase_budget = lambda: result
    assert session.supports_purchase_budget() is expected
