from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, DecimalException, localcontext
from types import MappingProxyType

from .fill_synthesis import FillSynthesisConfig


def price_with_slippage(
    *, side: str, price: float, slippage: float, daily_slippage: Decimal | None
) -> float:
    if side not in ("BUY", "SELL"):
        raise ValueError("invalid side")
    if daily_slippage is not None:
        adjustment = daily_slippage if side == "BUY" else -daily_slippage
        return float(Decimal(str(price)) * (1 + adjustment))
    return price * (1 + slippage if side == "BUY" else 1 - slippage)


def raw_fee(
    *,
    rate: float,
    fixed: float,
    multiplier: float,
    price: float,
    quantity: float | Decimal,
    commission_rate: Decimal | None,
) -> Decimal:
    values = [Decimal(str(value)) for value in (rate, fixed, multiplier)]
    if any(not value.is_finite() or value < 0 for value in values) or values[2] == 0:
        raise ValueError("invalid cost input")
    if commission_rate is not None:
        values[0], values[1] = commission_rate, Decimal(0)
    return Decimal(str(quantity)) * (Decimal(str(price)) * values[2] * values[0] + values[1])


def rounded_fee(raw: Decimal, *, round_fees: bool, config: FillSynthesisConfig) -> Decimal:
    if not round_fees:
        return raw
    return raw.quantize(Decimal(1).scaleb(-config.fee_decimals), rounding=config.fee_rounding)


@dataclass(frozen=True)
class FrozenCostRecord:
    symbol: str
    trading_date: date
    known_at: datetime
    rate: float
    fixed_per_lot: float
    multiplier: float
    close_rate: float | None = None
    close_today_rate: float | None = None
    close_fixed_per_lot: float | None = None
    close_today_fixed_per_lot: float | None = None


@dataclass(frozen=True)
class BarEstimationSnapshot:
    trading_day: date
    at: datetime
    costs: Mapping[str, FrozenCostRecord]
    slippage: float
    daily_slippage: Decimal | None
    commission_rate: Decimal | None
    round_fees: bool
    synthesis: FillSynthesisConfig
    precision: int
    rounding: str
    traps: Mapping[type[DecimalException], bool]
    emin: int
    emax: int
    clamp: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "costs", MappingProxyType(dict(self.costs)))
        object.__setattr__(self, "traps", MappingProxyType(dict(self.traps)))

    def cost(self, symbol: str, at: datetime) -> FrozenCostRecord:
        record = self.costs.get(symbol)
        if record is None or at != self.at or record.trading_date != self.trading_day:
            raise ValueError("requested cost is outside the estimation snapshot scope")
        return record

    def estimate_price(self, side: str, mark: float) -> float:
        with localcontext() as context:
            context.prec = self.precision
            context.rounding = self.rounding
            context.Emin = self.emin
            context.Emax = self.emax
            context.clamp = self.clamp
            for signal, enabled in self.traps.items():
                context.traps[signal] = enabled
            return price_with_slippage(
                side=side,
                price=mark,
                slippage=self.slippage,
                daily_slippage=self.daily_slippage,
            )

    def estimate_fee(
        self, config: FrozenCostRecord, at: datetime, price: float, quantity: float
    ) -> float:
        if at != self.at or config != self.costs.get(config.symbol):
            raise ValueError("requested cost is outside the estimation snapshot scope")
        with localcontext() as context:
            context.prec = self.precision
            context.rounding = self.rounding
            context.Emin = self.emin
            context.Emax = self.emax
            context.clamp = self.clamp
            for signal, enabled in self.traps.items():
                context.traps[signal] = enabled
            raw = raw_fee(
                rate=config.rate,
                fixed=config.fixed_per_lot,
                multiplier=config.multiplier,
                price=price,
                quantity=quantity,
                commission_rate=self.commission_rate,
            )
            return float(rounded_fee(raw, round_fees=self.round_fees, config=self.synthesis))
