from collections.abc import Iterator
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

from joseph_api.execution import ExecutionReport, OrderCommand

GATEWAY_ENTRY_POINT_GROUP = "joseph_trading_gw.gateways"


class FillEconomicsResolver(Protocol):
    """Return the quantity closing today's position for one fill."""

    def __call__(
        self,
        *,
        symbol: str,
        side: str,
        offset: str,
        trading_day: date,
        quantity: float,
        multiplier: float,
    ) -> float: ...


@runtime_checkable
class EstimationSnapshot(Protocol):
    def estimate_price(self, side: str, mark: float) -> float: ...

    def cost(self, symbol: str, at: datetime) -> Any: ...

    def estimate_fee(self, config: Any, at: datetime, price: float, quantity: float) -> float: ...


@runtime_checkable
class GatewayPlugin(Protocol):
    gateway_id: str

    def submit(self, command: OrderCommand) -> None: ...

    def cancel(self, order_id: str) -> None: ...

    def poll(self) -> Iterator[ExecutionReport]: ...


@runtime_checkable
class GatewaySession(Protocol):
    def submit(self, command: OrderCommand) -> None: ...

    def cancel(self, order_id: str) -> None: ...

    def reports(self) -> Iterator[ExecutionReport]: ...

    def bind_fill_economics(self, resolver: FillEconomicsResolver | None) -> bool: ...

    def estimate_opening_fee(
        self, *, symbol: str, trading_day: date, at: datetime, price: float, quantity: float
    ) -> float | None: ...


@runtime_checkable
class PurchaseReviewSession(GatewaySession, Protocol):
    def supports_purchase_review(self) -> bool: ...


@runtime_checkable
class EstimationSnapshotSession(GatewaySession, Protocol):
    def snapshot_estimates(
        self, *, symbols: frozenset[str], trading_day: date, at: datetime
    ) -> EstimationSnapshot: ...


@runtime_checkable
class LinkedOpenSession(GatewaySession, Protocol):
    def supports_linked_open(self) -> bool: ...

    def submit_linked_open(
        self,
        sell: OrderCommand,
        buy: OrderCommand,
        *,
        account_id: str,
        available_cash: Decimal,
        lot_size: int = 1,
    ) -> None: ...
