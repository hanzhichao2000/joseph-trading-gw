"""Stateless daily close quotes for cash instruments."""

from datetime import date, datetime
from decimal import Decimal, localcontext
from enum import Enum


class _Default(Enum):
    RATE = "default"


def _rate(value: float | Decimal) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise TypeError("rate must be numeric")
    result = Decimal(str(value))
    if not result.is_finite() or not 0 <= result < 10000:
        raise ValueError("rate must be finite and in [0, 10000) basis points")
    return result


class CashBarGateway:
    """Calculate signed notional and commission at a later daily close."""

    def __init__(
        self,
        *,
        fill_timing: str = "next_close",
        commission_bp: float | Decimal | _Default = _Default.RATE,
        slippage_bp: float | Decimal | _Default = _Default.RATE,
    ) -> None:
        if fill_timing != "next_close":
            raise ValueError("unsupported fill timing")
        self._commission = _rate(5 if commission_bp is _Default.RATE else commission_bp)
        self._slippage = _rate(0 if slippage_bp is _Default.RATE else slippage_bp)
        self.effective_params = {
            "fill_timing": fill_timing,
            "commission_bp": float(self._commission),
            "slippage_bp": float(self._slippage),
            "commission_source": "default" if commission_bp is _Default.RATE else "params",
            "slippage_source": "default" if slippage_bp is _Default.RATE else "params",
        }

    def quote(
        self, *, symbol: str, previous_day: date, day: date, close: Decimal, quantity: int
    ) -> tuple[Decimal, Decimal]:
        if (
            not isinstance(previous_day, date)
            or isinstance(previous_day, datetime)
            or not isinstance(day, date)
            or isinstance(day, datetime)
            or previous_day >= day
        ):
            raise ValueError("previous_day must precede day")
        if not isinstance(close, Decimal) or not close.is_finite() or close <= 0:
            raise ValueError("close must be a finite positive Decimal")
        if isinstance(quantity, bool) or not isinstance(quantity, int):
            raise TypeError("quantity must be an integer")
        if quantity == 0:
            return Decimal(0), Decimal(0)
        # Preserve all input digits through the multiplications; do not round to currency units.
        exponent = self._slippage.as_tuple().exponent
        assert isinstance(exponent, int)
        with localcontext() as context:
            context.prec = max(
                context.prec,
                len(close.as_tuple().digits)
                + len(str(abs(quantity)))
                + max(len(self._slippage.as_tuple().digits), -exponent + 5)
                + len(self._commission.as_tuple().digits)
                + 20,
            )
            slip = self._slippage / Decimal(10000)
            price = close * (1 + slip if quantity > 0 else 1 - slip)
            notional = price * quantity
            commission = abs(notional) * self._commission / Decimal(10000)
            return notional, commission


CASH_GATEWAYS = {"CashBarGateway": CashBarGateway}
