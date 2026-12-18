from collections.abc import Iterator
from datetime import date, datetime
from typing import Protocol, runtime_checkable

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
