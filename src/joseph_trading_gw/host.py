from collections.abc import Callable, Iterator
from datetime import date, datetime
from decimal import Decimal
from importlib.metadata import entry_points
from typing import Any, cast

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
    validate = getattr(factory, "validate_params", None)
    if validate is None:
        if params:
            raise GatewayError("unsupported gateway parameters")
        return {}
    return cast(dict[str, Any], validate(params))


def validate_gateway_execution(
    name: str, params: dict[str, Any], *, bar_class: str | None
) -> dict[str, Any]:
    """Validate trusted execution context and return session parameters."""
    if bar_class not in (None, "daily", "minute"):
        raise ValueError("unsupported execution bar class")
    validate_gateway_params(name, params)
    factory = discover_gateways()[name]
    validate = getattr(factory, "validate_execution", None)
    if validate is None:
        return params.copy()
    result = validate(params.copy(), bar_class=bar_class)
    if not isinstance(result, dict):
        raise GatewayError("invalid execution validation result")
    validate_gateway_params(name, result)
    return cast(dict[str, Any], result)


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
            if previous is not None and report.venue_clock < previous:
                raise GatewayError(f"report {report.report_id!r} has a backwards venue clock")
            self._clocks[report.order_id] = report.venue_clock
            yield report
