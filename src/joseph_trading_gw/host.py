from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from importlib.metadata import entry_points
from typing import Any, NamedTuple, cast

from joseph_api.execution import ExecutionReport, OrderCommand

from joseph_trading_gw.protocols import (
    GATEWAY_ENTRY_POINT_GROUP,
    EstimationSnapshot,
    FillEconomicsResolver,
    GatewayPlugin,
    GatewaySession,
)


class GatewayError(Exception):
    pass


GatewayFactory = Callable[..., GatewayPlugin]


def _discover(group: str) -> dict[str, Callable[..., Any]]:
    entries = list(entry_points(group=group))
    names = [entry.name for entry in entries]
    if len(names) != len(set(names)):
        raise GatewayError("duplicate gateway entry point names: " + ", ".join(sorted(names)))
    factories = {}
    for entry in entries:
        factory = entry.load()
        if not callable(factory):
            raise GatewayError(f"gateway entry point {entry.name!r} is not callable")
        factories[entry.name] = factory
    return factories


def discover_gateways() -> dict[str, GatewayFactory]:
    return _discover(GATEWAY_ENTRY_POINT_GROUP)


def discover_cash_gateways() -> dict[str, Callable[..., Any]]:
    """Discover stateless quote factories separately from order sessions."""
    return _discover("joseph_trading_gw.cash_gateways")


def validate_gateway_params(name: str, params: dict[str, Any]) -> dict[str, Any]:
    """Resolve a public settings snapshot without opening a feed or an order session."""
    factory = discover_gateways().get(name)
    if factory is None:
        raise GatewayError(f"unknown gateway {name!r}")
    return _validated_params(factory, params)


def _validated_params(factory: Any, params: dict[str, Any]) -> dict[str, Any]:
    validate = getattr(factory, "validate_params", None)
    if validate is None:
        if params:
            raise GatewayError("unsupported gateway parameters")
        return {}
    return cast(dict[str, Any], validate(params))


class ExecutionBinding(NamedTuple):
    """Session arguments and the public settings validated by the same factory."""

    params: dict[str, Any]
    effective: dict[str, Any]


def _participation(settings: dict[str, Any]) -> float:
    rate = settings.get("participation")
    if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not 0 < rate <= 1:
        raise GatewayError("opening participation must be numeric and in (0, 1]")
    return float(rate)


def resolve_gateway_execution(
    factory: Any,
    params: dict[str, Any],
    *,
    bar_class: str | None,
    observation: str | None = None,
    require_hooks: bool = False,
) -> ExecutionBinding:
    """Validate an execution input and return the settings used for this binding.

    A daily stream of independent observations uses observation="open".
    Adapt this pair to the Bar interface's opening_point token only here.
    """
    if bar_class == "opening_point" and observation is None:
        bar_class, observation = "daily", "open"
    if bar_class not in (None, "daily", "minute"):
        raise ValueError("unsupported execution bar class")
    if observation is not None and (bar_class, observation) != ("daily", "open"):
        raise ValueError("unsupported execution observation")
    opening = observation == "open"
    if (opening and "bar_class" in params) or params.get("bar_class") == "opening_point":
        raise GatewayError("opening class must be established by the execution context")
    if "accepts_opening_capacity" in params or "observation" in params:
        raise GatewayError("opening capability must come from the gateway")
    if bar_class == "minute" and params.get("fill_timing") == "next_close":
        raise ValueError("minute next_close is unsupported")
    if opening:
        if params.get("fill_timing") != "next_open":
            raise GatewayError("opening execution requires next_open")
        _participation(params)
    validate = getattr(factory, "validate_execution", None)
    if require_hooks and (
        not callable(validate) or not callable(getattr(factory, "validate_params", None))
    ):
        raise TypeError("gateway does not declare execution validation")
    initial = _validated_params(factory, params.copy())
    if validate is None:
        if opening:
            raise GatewayError("gateway lacks opening execution validation")
        result, effective = params.copy(), initial
    else:
        plugin_class = "opening_point" if opening else bar_class
        result = validate(params.copy(), bar_class=plugin_class)
        if not isinstance(result, dict):
            raise GatewayError("invalid execution validation result")
        effective = _validated_params(factory, result.copy())
    if not isinstance(effective, dict):
        raise GatewayError("invalid gateway settings")
    for settings in (result, effective):
        actual = settings.get("bar_class")
        if opening:
            if (
                actual != "opening_point"
                or settings.get("fill_timing") != "next_open"
                or _participation(settings) != _participation(params)
            ):
                raise GatewayError("inconsistent opening execution settings")
        elif actual == "opening_point" or (
            bar_class is not None and actual is not None and actual != bar_class
        ):
            raise GatewayError("unexpected execution class")
        elif settings.get("accepts_opening_capacity") or settings.get("observation") is not None:
            raise GatewayError("unexpected opening capability")
        timing = settings.get("fill_timing")
        if (bar_class == "minute" and timing == "next_close") or (
            "fill_timing" in params and timing != params["fill_timing"]
        ):
            raise GatewayError("unexpected execution timing")
    if opening and effective.get("accepts_opening_capacity") is not True:
        raise GatewayError("gateway lacks opening capacity support")
    return ExecutionBinding(result.copy(), effective.copy())


def validate_gateway_execution(
    name: str, params: dict[str, Any], *, bar_class: str | None, observation: str | None = None
) -> dict[str, Any]:
    """Validate trusted execution context and return session parameters."""
    factory = discover_gateways().get(name)
    if factory is None:
        raise GatewayError(f"unknown gateway {name!r}")
    return resolve_gateway_execution(
        factory, params, bar_class=bar_class, observation=observation
    ).params


def open_session(name: str, **inputs: Any) -> GatewaySession:
    factories = discover_gateways()
    if name not in factories:
        raise GatewayError(f"unknown gateway {name!r}; installed ids: {sorted(factories)}")
    plugin = factories[name](**inputs)
    if not isinstance(plugin, GatewayPlugin):
        raise GatewayError(f"gateway {name!r} does not implement GatewayPlugin")
    if plugin.gateway_id != name:
        raise GatewayError(f"gateway {name!r} returned plugin identity {plugin.gateway_id!r}")
    return _Session(plugin, name)


class _Session:
    def __init__(self, plugin: GatewayPlugin, gateway_id: str) -> None:
        self._plugin = plugin
        self._gateway_id = gateway_id
        self._orders: set[str] = set()
        self._clocks: dict[str, datetime] = {}

    def submit(self, command: OrderCommand) -> None:
        missing = set(command.after) - self._orders
        if missing:
            raise GatewayError(f"unknown dependencies: {sorted(missing)}")
        if command.order_id in self._orders:
            raise GatewayError(f"duplicate order {command.order_id!r}")
        self._plugin.submit(command)
        self._orders.add(command.order_id)
        self._clocks[command.order_id] = command.as_of

    def supports_linked_open(self) -> bool:
        supports = getattr(self._plugin, "supports_linked_open", None)
        return callable(supports) and supports() is True

    def submit_linked_open(
        self,
        sell: OrderCommand,
        buy: OrderCommand,
        *,
        account_id: str,
        available_cash: Decimal,
        lot_size: int = 1,
    ) -> None:
        submit = getattr(self._plugin, "submit_linked_open", None)
        if not self.supports_linked_open() or not callable(submit):
            raise GatewayError("linked open is unsupported by this gateway")
        if sell.order_id == buy.order_id or any(c.order_id in self._orders for c in (sell, buy)):
            raise GatewayError("duplicate linked order")
        if sell.after or buy.after:
            raise GatewayError("linked orders cannot have dependencies")
        submit(sell, buy, account_id=account_id, available_cash=available_cash, lot_size=lot_size)
        for command in (sell, buy):
            self._orders.add(command.order_id)
            self._clocks[command.order_id] = command.as_of

    def cancel(self, order_id: str) -> None:
        if order_id not in self._orders:
            raise GatewayError(f"unknown order {order_id!r}")
        self._plugin.cancel(order_id)

    def estimate_execution_price(self, *, side: str, price: float) -> float:
        estimator = getattr(self._plugin, "estimate_execution_price", None)
        return price if estimator is None else float(estimator(side=side, price=price))

    def bind_fill_economics(self, resolver: FillEconomicsResolver | None) -> bool:
        binder = getattr(self._plugin, "bind_fill_economics", None)
        if not callable(binder):
            return False
        binder(resolver)
        return True

    def supports_purchase_review(self) -> bool:
        supports = getattr(self._plugin, "supports_purchase_review", None)
        return callable(supports) and supports() is True

    def supports_purchase_budget(self) -> bool:
        supports = getattr(self._plugin, "supports_purchase_budget", None)
        return callable(supports) and supports() is True

    def estimate_opening_fee(
        self, *, symbol: str, trading_day: date, at: datetime, price: float, quantity: float
    ) -> float | None:
        estimator = getattr(self._plugin, "estimate_opening_fee", None)
        if estimator is None:
            return None
        result = estimator(
            symbol=symbol, trading_day=trading_day, at=at, price=price, quantity=quantity
        )
        return float(result) if result is not None else None

    def snapshot_estimates(
        self, *, symbols: frozenset[str], trading_day: date, at: datetime
    ) -> EstimationSnapshot:
        snapshot = getattr(self._plugin, "snapshot_estimates", None)
        if not callable(snapshot):
            raise GatewayError("estimation snapshot is unsupported by this gateway")
        result = snapshot(symbols=symbols, trading_day=trading_day, at=at)
        if not isinstance(result, EstimationSnapshot):
            raise GatewayError("gateway returned an invalid estimation snapshot")
        return result

    def reports(self) -> Iterator[ExecutionReport]:
        for report in self._plugin.poll():
            if report.order_id not in self._orders:
                raise GatewayError(
                    f"report {report.report_id!r} names unknown order {report.order_id!r}"
                )
            if report.gateway_id != self._gateway_id:
                raise GatewayError(
                    f"report {report.report_id!r} has foreign gateway {report.gateway_id!r}"
                )
            previous = self._clocks.get(report.order_id)
            current = report.venue_clock
            if previous is not None and previous.utcoffset() is not None:
                if current.utcoffset() is None:
                    raise GatewayError("incompatible venue clocks")
                previous, current = previous.astimezone(UTC), current.astimezone(UTC)
            elif previous is not None and current.utcoffset() is not None:
                raise GatewayError("incompatible venue clocks")
            if previous is not None and current < previous:
                raise GatewayError(f"report {report.report_id!r} has a backwards venue clock")
            self._clocks[report.order_id] = report.venue_clock
            yield report
