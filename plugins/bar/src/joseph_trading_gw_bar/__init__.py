from __future__ import annotations

import hashlib
import math
import random
from collections.abc import Iterator
from datetime import date, datetime, time
from decimal import ROUND_FLOOR, Decimal, getcontext, localcontext
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from joseph_api import RevisionRecord
from joseph_api.execution import ExecutionReport, ExecutionReportKind, OrderCommand

from .cash import _rate
from .estimation import (
    BarEstimationSnapshot,
    FrozenCostRecord,
    price_with_slippage,
    raw_fee,
    rounded_fee,
)
from .fill_synthesis import FillSynthesisConfig, split_quantities

if TYPE_CHECKING:
    from joseph_trading_gw import FillEconomicsResolver


@runtime_checkable
class BarLike(Protocol):
    symbol: str
    timestamp: datetime
    trading_date: date
    open: float
    high: float
    low: float
    close: float
    volume: float
    limit_up: float | None
    limit_down: float | None


@runtime_checkable
class BarFeed(Protocol):
    def fetch(self) -> BarLike | None: ...

    @property
    def ended(self) -> bool: ...


class CostRecord(Protocol):
    @property
    def symbol(self) -> str: ...

    @property
    def trading_date(self) -> date: ...

    @property
    def known_at(self) -> datetime: ...

    @property
    def rate(self) -> float: ...

    @property
    def fixed_per_lot(self) -> float: ...

    @property
    def multiplier(self) -> float: ...

    @property
    def close_rate(self) -> float | None: ...

    @property
    def close_today_rate(self) -> float | None: ...

    @property
    def close_fixed_per_lot(self) -> float | None: ...

    @property
    def close_today_fixed_per_lot(self) -> float | None: ...


class CostInputs(Protocol):
    @property
    def receipt(self) -> RevisionRecord: ...

    def cost(self, symbol: str, trading_day: date, at: datetime) -> CostRecord | None: ...


class BarGateway:
    """The bar gateway processes pushed bars and closes held orders when the feed ends."""

    @staticmethod
    def validate_execution(params: dict[str, Any], *, bar_class: str | None) -> dict[str, Any]:
        """Check the execution feed independently of the declared settings."""
        declared = params.get("bar_class")
        if declared is not None and bar_class is not None and declared != bar_class:
            raise ValueError("declared and actual execution bar class differ")
        if params.get("fill_timing") == "next_close" and bar_class != "daily":
            raise ValueError("next_close requires confirmed daily execution bars")
        if declared == "opening_point" and bar_class != "opening_point":
            raise ValueError("opening_point requires confirmed execution classification")
        if declared is None and bar_class in ("daily", "opening_point"):
            params["bar_class"] = bar_class
        return params

    @staticmethod
    def validate_params(params: dict[str, Any]) -> dict[str, Any]:
        """Validate public settings before market data access, excluding runtime inputs."""
        if params.keys() - {
            "commission_bp",
            "slippage_bp",
            "participation",
            "round_fees",
            "post_close_time",
            "fill_timing",
            "bar_class",
        }:
            raise ValueError("unsupported bar gateway parameter")
        fill_timing = params.get("fill_timing")
        if fill_timing not in ("same_close", "next_open", "next_close"):
            raise ValueError("fill_timing must be same_close, next_open or next_close")
        bar_class = params.get("bar_class")
        if bar_class not in (None, "daily", "minute", "opening_point"):
            raise ValueError("unsupported bar class")
        if bar_class == "minute" and fill_timing == "next_close":
            raise ValueError("next_close does not support minute bars")
        if type(params.get("round_fees", True)) is not bool:
            raise ValueError("round_fees must be a boolean")
        commission = _rate(params["commission_bp"]) if "commission_bp" in params else None
        slip = _rate(params.get("slippage_bp", 0))
        cap = params.get("participation")
        if "participation" in params and (
            isinstance(cap, bool) or not isinstance(cap, (int, float)) or not 0 <= cap <= 1
        ):
            raise ValueError("participation must be numeric and in [0, 1]")
        if bar_class == "opening_point" and (fill_timing != "next_open" or cap is None or cap <= 0):
            raise ValueError("opening_point requires next_open and positive participation")
        if bar_class == "daily" and fill_timing == "next_open" and cap is not None and cap > 0:
            raise ValueError("daily next_open participation requires trustworthy opening volume")
        close_time = params.get("post_close_time")
        if close_time is not None:
            if not isinstance(close_time, str) or len(close_time) != 5:
                raise ValueError("post_close_time must be HH:MM")
            try:
                parsed = time.fromisoformat(close_time)
            except ValueError as exc:
                raise ValueError("post_close_time must be HH:MM") from exc
            if parsed.strftime("%H:%M") != close_time:
                raise ValueError("post_close_time must be HH:MM")
        return {
            "fill_timing": fill_timing,
            "bar_class": bar_class,
            **({"post_close_time": close_time} if "post_close_time" in params else {}),
            "commission_source": "execution-costs" if commission is None else "params",
            "commission_bp": None if commission is None else float(commission),
            "slippage_source": "params" if "slippage_bp" in params else "default",
            "slippage_bp": float(slip),
            "participation": cap,
            **({"accepts_opening_capacity": True} if bar_class == "opening_point" else {}),
            **(
                {"accepts_opening_points": True}
                if bar_class == "daily"
                and fill_timing == "next_open"
                and "participation" not in params
                else {}
            ),
            **({"round_fees": params["round_fees"]} if "round_fees" in params else {}),
        }

    def __init__(
        self,
        feed: BarFeed,
        *,
        fill_timing: str | None = None,
        gateway_id: str = "NaiveBarGateway",
        slippage: float | None = None,
        slippage_bp: float | None = None,
        commission_bp: float | None = None,
        round_fees: bool = True,
        participation: float | None = None,
        synthesis: FillSynthesisConfig | None = None,
        cost_inputs: CostInputs | None = None,
        bar_class: str | None = None,
        post_close_time: str | None = None,
    ) -> None:
        if fill_timing not in ("same_close", "next_open", "next_close"):
            raise ValueError("fill_timing must be same_close, next_open or next_close")
        self._fill_timing = fill_timing
        if cost_inputs is None:
            raise ValueError("admitted cost inputs are required")
        if type(round_fees) is not bool:
            raise ValueError("round_fees must be a boolean")
        self._round_fees = round_fees
        if (
            bar_class in ("daily", "opening_point")
            and fill_timing == "next_open"
            and synthesis is not None
        ):
            raise ValueError("daily next_open does not support fill synthesis")
        self._synthesis = synthesis
        self._bar_class = bar_class
        self._cost_inputs = cost_inputs
        self.gateway_id = gateway_id
        self._feed = feed
        self._window_ended = False
        if slippage is not None and slippage_bp is not None:
            raise ValueError("use only one slippage unit")
        if slippage is not None and (
            isinstance(slippage, bool)
            or not isinstance(slippage, (int, float))
            or not 0 <= slippage < 1
        ):
            raise ValueError("slippage must be numeric and in [0, 1)")
        params = {
            "fill_timing": fill_timing,
            "bar_class": bar_class,
            "commission_bp": commission_bp,
            "slippage_bp": slippage_bp,
            "participation": participation,
            "post_close_time": post_close_time,
        }
        self.validate_params({k: v for k, v in params.items() if v is not None})
        self._post_close_time = (
            time.fromisoformat(post_close_time) if post_close_time is not None else None
        )
        self._slippage = slippage if slippage is not None else float(slippage_bp or 0.0) / 10000
        self._daily_slippage = (
            (Decimal(str(slippage)) if slippage is not None else _rate(slippage_bp or 0) / 10000)
            if bar_class == "daily"
            else None
        )
        self._commission_rate = (
            None if commission_bp is None else _rate(commission_bp) / Decimal(10000)
        )
        self._participation = participation
        self._opening_seen: set[tuple[str, date]] = set()
        self._opening_clock_aware: bool | None = None
        self._submitted_at: dict[str, datetime] = {}
        self._queued: list[OrderCommand] = []
        self._held: list[OrderCommand] = []
        self._bars: dict[str, BarLike] = {}
        self._budgets: dict[str, float] = {}
        self._fill_clock: dict[str, datetime] = {}
        self._terminal: set[str] = set()
        self._cancelled: set[str] = set()
        self._latest: datetime | None = None
        self._seen: set[str] = set()
        self._pairs: dict[str, OrderCommand] = {}
        self._pair_bars: dict[str, dict[tuple[date, datetime], dict[str, BarLike]]] = {}
        self._bar_budgets: dict[tuple[str, date, datetime], float] = {}
        self._open_pairs: dict[str, tuple[OrderCommand, OrderCommand, Decimal, int]] = {}
        self._open_bars: dict[str, dict[tuple[date, datetime], dict[str, BarLike]]] = {}
        self._paired_sells: set[str] = set()
        self._funding_claims: dict[str, set[str]] = {}
        self._conflicting_sources: set[str] = set()
        self._decision_days: dict[str, date] = {}
        self._post_close_orders: set[str] = set()
        self._resolver: FillEconomicsResolver | None = None

    def bind_fill_economics(self, resolver: FillEconomicsResolver | None) -> None:
        if resolver is not None and not callable(resolver):
            raise TypeError("fill economics resolver must be callable")
        self._resolver = resolver

    def supports_purchase_review(self) -> bool:
        return self._synthesis is None

    def supports_purchase_budget(self) -> bool:
        return (
            self._synthesis is None
            and self._bar_class == "daily"
            and self._fill_timing in ("next_open", "next_close")
        )

    def supports_linked_open(self) -> bool:
        return (
            self._bar_class == "daily"
            and self._fill_timing == "next_open"
            and self._synthesis is None
        )

    def submit_linked_open(
        self,
        sell: OrderCommand,
        buy: OrderCommand,
        *,
        account_id: str,
        available_cash: Decimal,
        lot_size: int = 1,
    ) -> None:
        if self._window_ended or self._feed.ended:
            raise ValueError("window has ended")
        if not self.supports_linked_open():
            raise ValueError("linked open is unsupported")
        if not isinstance(account_id, str) or not account_id.strip():
            raise ValueError("account identity is required")
        if (
            not isinstance(available_cash, Decimal)
            or not available_cash.is_finite()
            or available_cash < 0
        ):
            raise ValueError("available cash must be a nonnegative Decimal")
        if type(lot_size) is not int or lot_size <= 0:
            raise ValueError("lot size must be a positive integer")
        if (
            sell.order_id == buy.order_id
            or sell.order_id in self._seen
            or buy.order_id in self._seen
            or sell.side != "SELL"
            or sell.offset != "CLOSE"
            or buy.side != "BUY"
            or buy.offset != "OPEN"
            or sell.symbol == buy.symbol
            or sell.as_of != buy.as_of
            or any(
                c.type != "MARKET"
                or c.after
                or getattr(c, "funding_order_ids", None)
                or getattr(c, "exact_quantity", None) is not None
                or c.quantity is None
                or not float(c.quantity).is_integer()
                or c.quantity <= 0
                or int(c.quantity) % lot_size
                for c in (sell, buy)
            )
        ):
            raise ValueError("invalid linked open pair")
        submitted = max(self._now(sell), self._now(buy))
        self._open_pairs[buy.order_id] = (sell, buy, available_cash, lot_size)
        self._open_bars[buy.order_id] = {}
        for command in (sell, buy):
            self._submitted_at[command.order_id] = submitted
            self._seen.add(command.order_id)
            self._queued.append(command)

    @staticmethod
    def _check_opening_clock(stamp: datetime, expected: bool | None) -> bool:
        if not isinstance(stamp, datetime):
            raise ValueError("invalid opening_point clock")  # noqa: TRY004
        try:
            aware = stamp.utcoffset() is not None
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("invalid opening_point clock") from exc
        # Same-zone datetime ordering ignores fold. Require UTC or a fixed
        # offset for ambiguous and nonexistent local wall times.
        if aware and stamp.replace(fold=0).utcoffset() != stamp.replace(fold=1).utcoffset():
            raise ValueError("ambiguous opening_point clock")
        if expected is not None and aware != expected:
            raise ValueError("incompatible opening_point clocks: aware and naive")
        return aware

    def submit(self, command: OrderCommand) -> None:
        if command.order_id in self._seen:
            raise ValueError("duplicate order id")
        if (
            self._bar_class in ("daily", "opening_point")
            and self._fill_timing == "next_open"
            and (command.quantity is None or getattr(command, "funding_order_ids", None))
        ):
            raise ValueError("daily next_open does not support amount orders or funding pairs")
        clock_aware = None
        if self._bar_class == "opening_point":
            clock_aware = self._check_opening_clock(command.as_of, self._opening_clock_aware)
        if self._bar_class in ("daily", "opening_point") and self._fill_timing == "next_open":
            self._submitted_at[command.order_id] = self._now(command)
        self._seen.add(command.order_id)
        self._queued.append(command)
        if clock_aware is not None:
            self._opening_clock_aware = clock_aware

    def _decision_bar(self, command: OrderCommand) -> BarLike | None:
        bar = self._bars.get(command.symbol)
        if bar is None:
            return None
        if bar.timestamp == command.as_of:
            return bar
        if self._post_close_time is None or self._bar_class != "daily":
            return None
        try:
            decision = (
                command.as_of.astimezone(bar.timestamp.tzinfo)
                if bar.timestamp.tzinfo
                else command.as_of
            )
            if (command.as_of.utcoffset() is None) != (bar.timestamp.utcoffset() is None):
                return None
            if (
                bar.timestamp.time() == self._post_close_time
                and bar.timestamp.date() == bar.trading_date
                and decision.date() == bar.trading_date
                and command.as_of > bar.timestamp
            ):
                return bar
        except (ValueError, TypeError, OverflowError):
            return None
        return None

    def _post_close_bar(self, bar: BarLike) -> bool:
        return (
            self._post_close_time is not None
            and bar.timestamp.time() == self._post_close_time
            and bar.timestamp.date() == bar.trading_date
        )

    def _now(self, command: OrderCommand) -> datetime:
        return max(self._latest, command.as_of) if self._latest is not None else command.as_of

    def cancel(self, order_id: str) -> None:
        if order_id not in self._terminal and any(
            c.order_id == order_id for c in self._queued + self._held
        ):
            self._cancelled.add(order_id)

    def _report(
        self,
        command: OrderCommand,
        kind: ExecutionReportKind,
        clock: datetime,
        *,
        reason: str | None = None,
        price: float | None = None,
        quantity: float | None = None,
        trading_day: date | None = None,
    ) -> ExecutionReport:
        return ExecutionReport(
            report_id=f"{command.order_id}_{kind.value.upper()}",
            order_id=command.order_id,
            kind=kind,
            gateway_id=self.gateway_id,
            venue_clock=clock,
            reason=reason,
            price=price,
            quantity=quantity,
            trading_day=trading_day,
        )

    def _cancel(self, command: OrderCommand, clock: datetime, reason: str) -> ExecutionReport:
        self._terminal.add(command.order_id)
        self._cancelled.discard(command.order_id)
        return self._report(command, ExecutionReportKind.CANCEL, clock, reason=reason)

    def _ready(self, command: OrderCommand, clock: datetime) -> bool:
        return all(
            order_id in self._fill_clock and self._fill_clock[order_id] <= clock
            for order_id in command.after
        )

    def estimate_execution_price(self, *, side: str, price: float) -> float:
        """Apply adverse slippage to a raw mark, before matching limits and availability."""
        return price_with_slippage(
            side=side,
            price=price,
            slippage=self._slippage,
            daily_slippage=self._daily_slippage,
        )

    def _match_clock(self, bar: BarLike) -> datetime:
        if self._bar_class == "daily" and self._fill_timing == "next_open":
            opening = getattr(bar, "open_time", None)
            assert isinstance(opening, datetime)
            return opening
        return bar.timestamp

    def _match(self, command: OrderCommand, bar: BarLike) -> Iterator[ExecutionReport]:
        if command.order_id in self._post_close_orders:
            self._budgets[bar.symbol] = min(self._budgets[bar.symbol], bar.volume)
        if command.quantity is None:
            yield from self._match_cash_budget(command, bar)
            return
        assert command.quantity is not None
        if self._synthesis is not None:
            yield from self._match_synthetic(command, bar)
            return
        clock = self._match_clock(bar)
        if not self._ready(command, clock):
            yield self._cancel(command, clock, "dependency unfilled")
            return
        price = float(bar.close if self._fill_timing in ("same_close", "next_close") else bar.open)
        price = self.estimate_execution_price(side=command.side, price=price)
        unmarketable = (
            command.type == "LIMIT"
            and command.price is not None
            and (
                (command.side == "BUY" and price > command.price)
                or (command.side == "SELL" and price < command.price)
            )
        )
        limited = (
            command.side == "BUY" and bar.limit_up is not None and price >= bar.limit_up
        ) or (command.side == "SELL" and bar.limit_down is not None and price <= bar.limit_down)
        exact = getattr(command, "exact_quantity", None)
        exact_value = Decimal(exact) if exact is not None else None
        quantity = min(command.quantity, self._budgets[bar.symbol])
        if exact_value is not None and exact_value > Decimal(str(self._budgets[bar.symbol])):
            yield self._cancel(command, clock, "participation")
            return
        if limited or unmarketable or quantity <= 0:
            yield self._cancel(command, clock, "no fill at the bar")
            return
        affordable_remainder = False
        budget_hook = getattr(self._resolver, "purchase_budget", None)
        if (
            self._bar_class == "daily"
            and self._fill_timing in ("next_open", "next_close")
            and command.side == "BUY"
            and command.offset == "OPEN"
            and exact is None
            and budget_hook is not None
        ):
            if not callable(budget_hook):
                raise TypeError("purchase budget must be callable")
            budget_result = budget_hook(order_id=command.order_id, at=clock)
            if budget_result is not None:
                if (
                    not isinstance(budget_result, tuple)
                    or len(budget_result) != 2
                    or not isinstance(budget_result[0], Decimal)
                    or not budget_result[0].is_finite()
                    or budget_result[0] < 0
                    or type(budget_result[1]) is not int
                    or budget_result[1] <= 0
                ):
                    raise ValueError("invalid purchase budget")
                budget, lot = budget_result
                if not math.isfinite(price) or price <= 0:
                    raise ValueError("invalid purchase price")
                with localcontext() as context:
                    context.prec = 1000
                    decimal_price = Decimal(str(price))
                    lower, upper = 0, int(Decimal(str(quantity)) // lot)
                    while lower < upper:
                        middle = (lower + upper + 1) // 2
                        candidate = middle * lot
                        estimate = self._fee(
                            command,
                            bar,
                            price,
                            candidate,
                            FillSynthesisConfig(),
                            clock,
                            estimate=True,
                        )
                        if decimal_price * candidate + estimate <= budget:
                            lower = middle
                        else:
                            upper = middle - 1
                    affordable = lower * lot
                if affordable == 0:
                    yield self._cancel(command, clock, "insufficient cash at execution")
                    return
                affordable_remainder = affordable < quantity
                quantity = affordable
        amount = self._fee(
            command, bar, price, exact_value or quantity, FillSynthesisConfig(), clock
        )
        review = getattr(self._resolver, "review_purchase", None)
        if command.side == "BUY" and command.offset == "OPEN" and review is not None:
            if not callable(review):
                raise TypeError("purchase review must be callable")
            reason = review(
                order_id=command.order_id,
                at=clock,
                price=price,
                quantity=quantity,
                fee=float(amount),
            )
            if reason is not None:
                if not isinstance(reason, str) or not reason.strip():
                    raise ValueError("purchase review must return a nonempty reason or None")
                yield self._cancel(command, clock, reason)
                return
        fill_data: dict[str, Any] = {
            "report_id": f"{command.order_id}_FILL",
            "order_id": command.order_id,
            "kind": ExecutionReportKind.FILL,
            "gateway_id": self.gateway_id,
            "venue_clock": clock,
            "price": price,
            "quantity": quantity,
            "trading_day": bar.trading_date,
            "fee": float(amount),
        }
        if exact is not None:
            fill_data["exact_quantity"] = exact
        fill = ExecutionReport.model_validate(fill_data)
        yield self._report(command, ExecutionReportKind.PLACED, clock)
        if command.order_id in self._open_pairs and command.order_id in self._cancelled:
            yield self._cancel(command, clock, "cancelled by the order owner")
            return
        yield fill
        self._budgets[bar.symbol] -= quantity
        if quantity < command.quantity:
            yield self._cancel(
                command,
                clock,
                "unaffordable remainder" if affordable_remainder else "participation",
            )
        else:
            self._fill_clock[command.order_id] = clock
            self._terminal.add(command.order_id)

    def _match_cash_budget(
        self, command: OrderCommand, bar: BarLike, cash_budget: Decimal | None = None
    ) -> Iterator[ExecutionReport]:
        if not self._ready(command, self._match_clock(bar)):
            yield self._cancel(command, bar.timestamp, "dependency unfilled")
            return
        price = float(bar.close if self._fill_timing in ("same_close", "next_close") else bar.open)
        price = self.estimate_execution_price(side="BUY", price=price)
        if (
            not math.isfinite(price)
            or price <= 0
            or not math.isfinite(bar.volume)
            or bar.volume <= 0
            or (bar.limit_up is not None and price >= bar.limit_up)
            or (command.type == "LIMIT" and command.price is not None and price > command.price)
        ):
            yield self._cancel(command, bar.timestamp, "no fill at the bar")
            return
        budget = cash_budget if cash_budget is not None else Decimal(str(command.cash_budget))
        with localcontext() as context:
            context.prec = 1000
            decimal_price = Decimal(str(price))
            step = Decimal("0.000000000001")
            upper = int(budget / decimal_price / step)
            lower = 0
            while lower < upper:
                middle = (lower + upper + 1) // 2
                quantity = Decimal(middle) * step
                fee = self._fee(
                    command,
                    bar,
                    price,
                    quantity,
                    FillSynthesisConfig(),
                    bar.timestamp,
                    estimate=True,
                )
                if quantity * decimal_price + fee <= budget:
                    lower = middle
                else:
                    upper = middle - 1
            quantity = Decimal(lower) * step
            if lower == 0 or quantity > Decimal(str(self._budgets[bar.symbol])):
                yield self._cancel(command, bar.timestamp, "no fill at the bar")
                return
            fee = self._fee(command, bar, price, quantity, FillSynthesisConfig(), bar.timestamp)
            exact = format(quantity, "f").rstrip("0").rstrip(".")
            fill = ExecutionReport.model_validate(
                {
                    "report_id": f"{command.order_id}_FILL",
                    "order_id": command.order_id,
                    "kind": ExecutionReportKind.FILL,
                    "gateway_id": self.gateway_id,
                    "venue_clock": bar.timestamp,
                    "price": price,
                    "quantity": float(quantity),
                    "exact_quantity": exact,
                    "terminal": True,
                    "trading_day": bar.trading_date,
                    "fee": float(fee),
                }
            )
        yield self._report(command, ExecutionReportKind.PLACED, bar.timestamp)
        yield fill
        self._budgets[bar.symbol] -= float(quantity)
        self._fill_clock[command.order_id] = bar.timestamp
        self._terminal.add(command.order_id)

    @staticmethod
    def _cost_at(cost: Any, at: datetime) -> datetime:
        if at.utcoffset() is None and cost.known_at.utcoffset() is not None:
            return at.replace(tzinfo=cost.known_at.tzinfo)
        return at

    def estimate_opening_fee(
        self,
        *,
        symbol: str,
        trading_day: date,
        at: datetime,
        price: float,
        quantity: float,
    ) -> float:
        cost = self._cost_inputs.cost(symbol, trading_day, at)
        if cost is None or cost.symbol != symbol or cost.trading_date != trading_day:
            raise ValueError("missing or mismatched cost input")
        if cost.known_at > self._cost_at(cost, at):
            raise ValueError("cost input is not yet known")
        return float(
            self._round_fee(
                self._raw_fee(cost.rate, cost.fixed_per_lot, cost.multiplier, price, quantity),
                self._synthesis or FillSynthesisConfig(),
            )
        )

    def snapshot_estimates(
        self, *, symbols: frozenset[str], trading_day: date, at: datetime
    ) -> BarEstimationSnapshot:
        records = {}
        for symbol in sorted(symbols):
            record = self._cost_inputs.cost(symbol, trading_day, at)
            if record is None or record.symbol != symbol or record.trading_date != trading_day:
                raise ValueError("missing or mismatched cost input")
            if record.known_at > self._cost_at(record, at):
                raise ValueError("cost input is not yet known")
            records[symbol] = FrozenCostRecord(
                symbol=record.symbol,
                trading_date=record.trading_date,
                known_at=record.known_at,
                rate=record.rate,
                fixed_per_lot=record.fixed_per_lot,
                multiplier=record.multiplier,
                close_rate=record.close_rate,
                close_today_rate=record.close_today_rate,
                close_fixed_per_lot=record.close_fixed_per_lot,
                close_today_fixed_per_lot=record.close_today_fixed_per_lot,
            )
        return BarEstimationSnapshot(
            trading_day=trading_day,
            at=at,
            costs=records,
            slippage=self._slippage,
            daily_slippage=self._daily_slippage,
            commission_rate=self._commission_rate,
            round_fees=self._round_fees,
            synthesis=self._synthesis or FillSynthesisConfig(),
            precision=getcontext().prec,
            rounding=getcontext().rounding,
            traps=dict(getcontext().traps),
            emin=getcontext().Emin,
            emax=getcontext().Emax,
            clamp=getcontext().clamp,
        )

    def _raw_fee(
        self,
        rate: float,
        fixed: float,
        multiplier: float,
        price: float,
        quantity: float | Decimal,
    ) -> Decimal:
        return raw_fee(
            rate=rate,
            fixed=fixed,
            multiplier=multiplier,
            price=price,
            quantity=quantity,
            commission_rate=self._commission_rate,
        )

    def _round_fee(self, raw: Decimal, config: FillSynthesisConfig) -> Decimal:
        return rounded_fee(raw, round_fees=self._round_fees, config=config)

    def _today_quantity(
        self, command: OrderCommand, day: date, quantity: Decimal, multiplier: float
    ) -> Decimal:
        if self._resolver is None:
            return quantity if command.offset == "CLOSE_TODAY" else Decimal(0)
        if not math.isfinite(multiplier) or multiplier <= 0:
            raise ValueError("invalid cost input")
        actual = float(quantity)
        today = self._resolver(
            symbol=command.symbol,
            side=command.side,
            offset=command.offset,
            trading_day=day,
            quantity=actual,
            multiplier=multiplier,
        )
        if (
            isinstance(today, bool)
            or not isinstance(today, (int, float))
            or not 0 <= today <= actual
            or (command.offset in ("OPEN", "CLOSE_YESTERDAY") and today != 0)
            or (command.offset == "CLOSE_TODAY" and today != actual)
        ):
            raise ValueError("invalid close-today quantity")
        return quantity if today == actual else Decimal(str(today))

    def _fee(
        self,
        command: OrderCommand,
        bar: BarLike,
        price: float,
        quantity: float | Decimal,
        config: FillSynthesisConfig,
        at: datetime,
        *,
        estimate: bool = False,
    ) -> Decimal:
        cost = self._cost_inputs.cost(command.symbol, bar.trading_date, at)
        if cost is None or cost.symbol != command.symbol or cost.trading_date != bar.trading_date:
            raise ValueError("missing or mismatched cost input")
        if cost.known_at > self._cost_at(cost, at):
            raise ValueError("cost input is not yet known")
        rate, fixed = cost.rate, cost.fixed_per_lot
        if command.offset in ("CLOSE", "CLOSE_YESTERDAY", "CLOSE_TODAY"):
            rate = cost.close_rate if cost.close_rate is not None else rate
            fixed = cost.close_fixed_per_lot if cost.close_fixed_per_lot is not None else fixed
        total = Decimal(str(quantity))
        today = (
            Decimal(0)
            if estimate
            else self._today_quantity(command, bar.trading_date, total, cost.multiplier)
        )
        raw = Decimal(0)
        if total > today:
            raw = self._raw_fee(rate, fixed, cost.multiplier, price, total - today)
        if today:
            rate = cost.close_today_rate if cost.close_today_rate is not None else rate
            fixed = (
                cost.close_today_fixed_per_lot
                if cost.close_today_fixed_per_lot is not None
                else fixed
            )
            raw += self._raw_fee(rate, fixed, cost.multiplier, price, today)
        return self._round_fee(raw, config)

    def _match_synthetic(self, command: OrderCommand, bar: BarLike) -> Iterator[ExecutionReport]:
        assert command.quantity is not None
        config = self._synthesis
        costs = self._cost_inputs
        assert config is not None and costs is not None
        if not self._ready(command, self._match_clock(bar)):
            yield self._cancel(command, bar.timestamp, "dependency unfilled")
            return
        reference = bar.close if self._fill_timing in ("same_close", "next_close") else bar.open
        if not math.isfinite(reference) or reference <= 0:
            raise ValueError("invalid reference price")
        target = self.estimate_execution_price(side=command.side, price=reference)
        budgeted_quantity = min(command.quantity, self._budgets[bar.symbol])
        if budgeted_quantity <= 0:
            yield self._cancel(command, bar.timestamp, "participation")
            return
        lower, upper = bar.low, bar.high
        if command.side == "BUY" and bar.limit_up is not None:
            if target >= bar.limit_up:
                yield self._cancel(command, bar.timestamp, "no fill at the bar")
                return
            upper = min(upper, math.nextafter(bar.limit_up, -math.inf))
        elif command.side == "SELL" and bar.limit_down is not None:
            if target <= bar.limit_down:
                yield self._cancel(command, bar.timestamp, "no fill at the bar")
                return
            lower = max(lower, math.nextafter(bar.limit_down, math.inf))
        if command.type == "LIMIT" and command.price is not None:
            if command.side == "BUY":
                upper = min(upper, command.price)
            else:
                lower = max(lower, command.price)
        if self._slippage > 0:
            if command.side == "BUY":
                lower = max(lower, target)
            else:
                upper = min(upper, target)
        unmet = []
        if lower > upper:
            if target < bar.low or target > bar.high:
                unmet.append("ohlc")
            price = target
        else:
            price = min(max(target, lower), upper)
        if (
            command.type == "LIMIT"
            and command.price is not None
            and (
                (command.side == "BUY" and price > command.price)
                or (command.side == "SELL" and price < command.price)
            )
        ):
            unmet.append("limit")
        if budgeted_quantity > bar.volume:
            unmet.append("volume")
        tolerance = 0 if config.mode == "greedy" else config.price_tolerance_bps
        seed = f"{config.seed}|{bar.symbol}|{bar.timestamp.isoformat()}|{command.order_id}"
        rng = random.Random(int.from_bytes(hashlib.sha256(seed.encode()).digest(), "big"))
        count = (
            config.fills_per_bar
            if config.mode == "greedy"
            else rng.randint(config.min_fills, config.max_fills)
        )
        weights = (
            [1.0] * count
            if config.mode == "greedy"
            else [rng.random() + 0.01 for _ in range(count)]
        )
        quantities = split_quantities(budgeted_quantity, weights)
        prices = [price] * len(quantities)
        if config.mode == "sample" and lower <= upper:
            radius = reference * config.price_tolerance_bps / 10000
            sample_lower = max(lower, target - radius)
            sample_upper = min(upper, target + radius)
            if sample_lower <= sample_upper:
                prices = [rng.uniform(sample_lower, sample_upper) for _ in quantities]
        deviation = (
            sum(p * (q / budgeted_quantity) for p, q in zip(prices, quantities, strict=True))
            / reference
            - 1
        ) * 10000
        if abs(deviation) > tolerance + 1e-9:
            unmet.append("reference_vwap")
        reports = []
        bar_start = getattr(bar, "open_time", None) or bar.timestamp
        if bar_start > bar.timestamp:
            raise ValueError("bar open_time is after timestamp")
        start = max(
            bar_start,
            command.as_of,
            max((self._fill_clock[o] for o in command.after), default=command.as_of),
        )
        if start > bar.timestamp:
            raise ValueError("bar ends before order is executable")
        times = (
            sorted(start + (bar.timestamp - start) * rng.random() for _ in quantities)
            if config.mode == "sample"
            else [bar.timestamp] * count
        )
        for index, quantity in enumerate(quantities):
            amount = self._fee(command, bar, prices[index], quantity, config, times[index])
            report = ExecutionReport.model_validate(
                {
                    "report_id": f"{command.order_id}_FILL_{index + 1}",
                    "order_id": command.order_id,
                    "kind": ExecutionReportKind.FILL,
                    "gateway_id": self.gateway_id,
                    "venue_clock": times[index],
                    "price": prices[index],
                    "quantity": quantity,
                    "trading_day": bar.trading_date,
                    "fee": float(amount),
                    "synthetic": {
                        "method": config.mode,
                        "unmet_constraints": unmet,
                        "price_deviation_bps": deviation,
                        "review_warning": bool(unmet),
                    },
                }
            )
            if self._resolver is None:
                reports.append(report)
            else:
                # The account owner applies this fill before resolving the next one.
                if index == 0:
                    yield self._report(command, ExecutionReportKind.PLACED, times[0])
                yield report
        if reports:
            yield self._report(command, ExecutionReportKind.PLACED, times[0])
            yield from reports
        self._budgets[bar.symbol] -= budgeted_quantity
        if budgeted_quantity < command.quantity:
            yield self._cancel(command, bar.timestamp, "participation")
        else:
            self._fill_clock[command.order_id] = bar.timestamp
            self._terminal.add(command.order_id)

    def _validate_opening_batch(self, bars: list[BarLike]) -> None:
        """Validate the complete batch before publishing reports or changing order state."""
        seen: set[tuple[str, date]] = set()
        previous = self._latest
        clock_aware = self._opening_clock_aware
        for bar in bars:
            if not isinstance(bar.timestamp, datetime) or type(bar.trading_date) is not date:
                raise ValueError("invalid opening_point clock")
            clock_aware = self._check_opening_clock(bar.timestamp, clock_aware)
            kind = getattr(bar, "execution_point", None)
            opening_key = (bar.symbol, bar.trading_date)
            if kind == "open" and (opening_key in self._opening_seen or opening_key in seen):
                raise ValueError("duplicate opening point")
            try:
                if previous is not None and bar.timestamp < previous:
                    raise ValueError("opening_point timestamps must be nondecreasing")
            except TypeError as exc:
                raise ValueError("incompatible opening_point timestamps") from exc
            previous = bar.timestamp
            capacity = getattr(bar, "opening_capacity", None)
            prices = (bar.open, bar.high, bar.low, bar.close)
            valid_price = (
                all(
                    not isinstance(price, bool) and isinstance(price, (int, float))
                    for price in prices
                )
                and math.isfinite(bar.open)
                and bar.open > 0
                and bar.open == bar.high == bar.low == bar.close
            )
            if not (
                kind in ("open", "valuation")
                and valid_price
                and not isinstance(bar.volume, bool)
                and bar.volume == 0
                and not getattr(bar, "is_opening_point", False)
            ):
                raise ValueError("invalid opening_point bar")
            for limit in (bar.limit_up, bar.limit_down):
                if limit is not None and (
                    isinstance(limit, bool)
                    or not isinstance(limit, (int, float))
                    or not math.isfinite(limit)
                ):
                    raise ValueError("invalid opening_point price limit")
            if kind == "valuation":
                if capacity is not None:
                    raise ValueError("valuation must not declare opening capacity")
                continue
            if getattr(bar, "open_time", None) != bar.timestamp:
                raise ValueError("opening point requires open_time equal to timestamp")
            if (
                isinstance(capacity, bool)
                or not isinstance(capacity, (int, float))
                or not math.isfinite(capacity)
                or capacity <= 0
            ):
                raise ValueError("opening capacity must be positive and finite")
            seen.add(opening_key)

    def poll(self) -> Iterator[ExecutionReport]:
        if self._window_ended:
            queued, self._queued = self._queued, []
            for command in queued:
                yield self._cancel(command, self._now(command), "window end")
            return
        if self._bar_class == "opening_point":
            incoming: list[BarLike] = []
            while (bar := self._feed.fetch()) is not None:
                incoming.append(bar)
            self._validate_opening_batch(incoming)
            if self._queued:
                yield from self._poll([], suppress_window_end=True)
            yield from self._poll(incoming)
            return
        if self._queued and (
            self._open_pairs
            or any(getattr(c, "funding_order_ids", None) for c in self._queued + self._held)
        ):
            feed = self._feed

            class EmptyFeed:
                ended = False

                def fetch(self) -> None:
                    return None

            self._feed = EmptyFeed()
            try:
                yield from self._poll()
            finally:
                self._feed = feed
        yield from self._poll()

    def _poll(
        self, incoming: list[BarLike] | None = None, *, suppress_window_end: bool = False
    ) -> Iterator[ExecutionReport]:
        funding_claims: dict[str, list[str]] = {}
        for command in self._queued:
            for ref in set(getattr(command, "funding_order_ids", None) or ()):
                funding_claims.setdefault(ref, []).append(command.order_id)
        conflicting_sources = {
            ref
            for ref, claims in funding_claims.items()
            if len(claims) + len(self._funding_claims.get(ref, ())) > 1
            or ref in self._paired_sells
            or ref in self._terminal
        }
        for ref, claims in funding_claims.items():
            self._funding_claims.setdefault(ref, set()).update(claims)
        self._conflicting_sources.update(conflicting_sources)
        conflicting_buys = {
            order_id for ref in conflicting_sources for order_id in funding_claims[ref]
        }
        for buy_id, sell in list(self._pairs.items()):
            if sell.order_id not in conflicting_sources:
                continue
            buy = next((c for c in self._held if c.order_id == buy_id), None)
            self._held = [c for c in self._held if c.order_id not in (buy_id, sell.order_id)]
            del self._pairs[buy_id]
            self._pair_bars.pop(buy_id, None)
            yield self._cancel(sell, self._now(sell), "invalid funding pair")
            if buy is not None:
                yield self._cancel(buy, self._now(buy), "invalid funding pair")
        for held_source in list(self._held):
            if held_source.order_id in conflicting_sources:
                self._held.remove(held_source)
                yield self._cancel(held_source, self._now(held_source), "invalid funding pair")
        deferred: list[tuple[OrderCommand, BarLike]] = []
        if incoming is None:
            incoming = []
            while (bar := self._feed.fetch()) is not None:
                incoming.append(bar)
        for bar in incoming:
            budget_volume = bar.volume
            kind = getattr(bar, "execution_point", None)
            if self._bar_class == "opening_point":
                self._opening_clock_aware = self._check_opening_clock(
                    bar.timestamp, self._opening_clock_aware
                )
                if kind == "valuation":
                    self._latest = bar.timestamp
                    self._bars[bar.symbol] = bar
                    continue
                capacity = getattr(bar, "opening_capacity", None)
                assert isinstance(capacity, (int, float))
                budget_volume = capacity
                self._opening_seen.add((bar.symbol, bar.trading_date))
            elif kind is not None or getattr(bar, "opening_capacity", None) is not None:
                raise ValueError("execution point requires opening_point bar class")
            if self._bar_class == "daily" and self._fill_timing == "next_open":
                opening = getattr(bar, "open_time", None)
                point = (
                    self._participation is None
                    and getattr(bar, "is_opening_point", None) is True
                    and opening == bar.timestamp
                    and bar.open == bar.high == bar.low == bar.close
                    and bar.volume == 0
                )
                marked = getattr(bar, "is_opening_point", None) is True
                if (marked and not point) or (
                    not marked and (opening is None or opening >= bar.timestamp)
                ):
                    raise ValueError(
                        "daily next_open requires an open_time before the bar timestamp"
                    )
            self._latest = bar.timestamp
            self._bars[bar.symbol] = bar
            self._budgets[bar.symbol] = (
                float("inf")
                if self._participation is None
                else float(
                    (
                        Decimal(str(budget_volume)) * Decimal(str(self._participation))
                    ).to_integral_value(rounding=ROUND_FLOOR)
                )
            )
            bar_key = (bar.symbol, bar.trading_date, bar.timestamp)
            self._budgets[bar.symbol] = self._bar_budgets.setdefault(
                bar_key, self._budgets[bar.symbol]
            )
            for pair_id, (sell, buy, _, _) in self._open_pairs.items():
                clock = self._match_clock(bar)
                if (
                    bar.symbol in (sell.symbol, buy.symbol)
                    and clock > self._submitted_at[sell.order_id]
                ):
                    self._open_bars[pair_id].setdefault((bar.trading_date, clock), {})[
                        bar.symbol
                    ] = bar
            for pair_id, pair_sell in self._pairs.items():
                pair_buy = next((c for c in self._held if c.order_id == pair_id), None)
                if pair_buy is not None and bar.symbol in (pair_sell.symbol, pair_buy.symbol):
                    self._pair_bars.setdefault(pair_id, {}).setdefault(
                        (bar.trading_date, bar.timestamp), {}
                    )[bar.symbol] = bar
            remaining = []
            for command in self._held:
                if (
                    any(
                        command.order_id in (s.order_id, b.order_id)
                        for s, b, _, _ in self._open_pairs.values()
                    )
                    or command.order_id in self._paired_sells
                    or command.order_id in self._pairs
                    or command.order_id in funding_claims
                    or getattr(command, "funding_order_ids", None)
                ):
                    remaining.append(command)
                elif command.order_id in self._cancelled:
                    yield self._cancel(command, self._now(command), "cancelled by the order owner")
                elif (
                    command.symbol == bar.symbol
                    and self._submitted_at.get(command.order_id, command.as_of)
                    < self._match_clock(bar)
                    and (
                        self._fill_timing != "next_close"
                        or (
                            bar.trading_date > self._decision_days[command.order_id]
                            and (
                                command.order_id not in self._post_close_orders
                                or self._post_close_bar(bar)
                            )
                        )
                    )
                ):
                    if self._ready(command, self._match_clock(bar)):
                        if command.order_id in self._post_close_orders and (
                            not math.isfinite(bar.volume) or bar.volume <= 0
                        ):
                            yield self._cancel(command, bar.timestamp, "no fill at the bar")
                        else:
                            yield from self._match(command, bar)
                    else:
                        deferred.append((command, bar))
                else:
                    remaining.append(command)
            self._held = remaining
            self._bar_budgets[bar_key] = self._budgets[bar.symbol]
        while deferred:
            waiting = []
            for command, bar in deferred:
                if self._ready(command, self._match_clock(bar)):
                    budget_key = (bar.symbol, bar.trading_date, bar.timestamp)
                    self._budgets[bar.symbol] = self._bar_budgets[budget_key]
                    if command.order_id in self._post_close_orders and (
                        not math.isfinite(bar.volume) or bar.volume <= 0
                    ):
                        yield self._cancel(command, bar.timestamp, "no fill at the bar")
                    else:
                        yield from self._match(command, bar)
                    self._bar_budgets[budget_key] = self._budgets[bar.symbol]
                else:
                    waiting.append((command, bar))
            if len(waiting) == len(deferred):
                break
            deferred = waiting
        for pair_id, (sell, buy, cash, lot_size) in list(self._open_pairs.items()):
            if sell not in self._held or buy not in self._held:
                continue
            candidates = self._open_bars[pair_id]
            common = sorted(
                key
                for key, bars in candidates.items()
                if sell.symbol in bars and buy.symbol in bars
            )
            if sell.order_id in self._cancelled or buy.order_id in self._cancelled:
                yield self._cancel(sell, self._now(sell), "cancelled by the order owner")
                yield self._cancel(buy, self._now(buy), "dependency unfilled")
            elif not common:
                continue
            else:
                key = common[0]
                # Never pair a later common bar after either side already observed an earlier open.
                if key != min(candidates):
                    yield self._cancel(sell, key[1], "opening pair unavailable")
                    yield self._cancel(buy, key[1], "dependency unfilled")
                else:
                    sell_bar, buy_bar = candidates[key][sell.symbol], candidates[key][buy.symbol]
                    open_sell_key, open_buy_key = (
                        (sell.symbol, sell_bar.trading_date, sell_bar.timestamp),
                        (buy.symbol, buy_bar.trading_date, buy_bar.timestamp),
                    )
                    self._budgets[sell.symbol] = self._bar_budgets[open_sell_key]
                    self._budgets[buy.symbol] = self._bar_budgets[open_buy_key]
                    sell_price = self.estimate_execution_price(side="SELL", price=sell_bar.open)
                    sell_available = (
                        math.isfinite(sell_price)
                        and sell_price > 0
                        and (
                            (math.isfinite(sell_bar.volume) and sell_bar.volume > 0)
                            or getattr(sell_bar, "is_opening_point", False) is True
                        )
                    )
                    try:
                        sell_reports = (
                            list(self._match(sell, sell_bar))
                            if sell_available
                            else [self._cancel(sell, key[1], "no fill at the bar")]
                        )
                    except ValueError as exc:
                        sell_reports = [self._cancel(sell, key[1], str(exc))]
                    yield from sell_reports
                    fills = [r for r in sell_reports if r.kind is ExecutionReportKind.FILL]
                    if (
                        len(fills) != 1
                        or fills[0].quantity != sell.quantity
                        or sell.order_id not in self._fill_clock
                    ):
                        yield self._cancel(buy, key[1], "dependency unfilled")
                    elif buy.order_id in self._cancelled:
                        yield self._cancel(buy, key[1], "cancelled by the order owner")
                    else:
                        fill = fills[0]
                        assert (
                            fill.price is not None
                            and fill.quantity is not None
                            and fill.fee is not None
                        )
                        budget = (
                            cash
                            + Decimal(str(fill.price)) * Decimal(str(fill.quantity))
                            - Decimal(str(fill.fee))
                        )
                        price = self.estimate_execution_price(side="BUY", price=buy_bar.open)
                        max_lots = int(buy.quantity // lot_size) if buy.quantity is not None else 0
                        if (
                            not math.isfinite(price)
                            or price <= 0
                            or not (
                                (math.isfinite(buy_bar.volume) and buy_bar.volume > 0)
                                or getattr(buy_bar, "is_opening_point", False) is True
                            )
                        ):
                            max_lots = 0
                        low, high = 0, max_lots
                        try:
                            while low < high:
                                mid = (low + high + 1) // 2
                                q = mid * lot_size
                                fee = self._fee(
                                    buy,
                                    buy_bar,
                                    price,
                                    q,
                                    FillSynthesisConfig(),
                                    key[1],
                                    estimate=True,
                                )
                                if Decimal(str(price)) * q + fee <= budget:
                                    low = mid
                                else:
                                    high = mid - 1
                        except ValueError as exc:
                            yield self._cancel(buy, key[1], str(exc))
                        else:
                            if not low:
                                yield self._cancel(buy, key[1], "insufficient funds")
                            else:
                                yield from self._match(
                                    buy.model_copy(update={"quantity": low * lot_size}), buy_bar
                                )
                                if (
                                    buy.order_id in self._fill_clock
                                    and buy.quantity is not None
                                    and low * lot_size < buy.quantity
                                ):
                                    yield self._cancel(buy, key[1], "unaffordable remainder")
                    self._bar_budgets[open_sell_key] = self._budgets[sell.symbol]
                    self._bar_budgets[open_buy_key] = self._budgets[buy.symbol]
            self._held = [c for c in self._held if c.order_id not in (sell.order_id, buy.order_id)]
            del self._open_pairs[pair_id]
            del self._open_bars[pair_id]
        for buy_id, sell in list(self._pairs.items()):
            sell_key = buy_key = None
            buy = next((c for c in self._held if c.order_id == buy_id), None)
            if buy is None or sell not in self._held:
                continue
            if buy_id in self._cancelled or sell.order_id in self._cancelled:
                yield self._cancel(sell, self._now(sell), "cancelled by the order owner")
                yield self._cancel(buy, self._now(buy), "dependency unfilled")
            else:
                candidates = self._pair_bars.get(buy_id, {})
                common = sorted(
                    key
                    for key, bars in candidates.items()
                    if sell.symbol in bars
                    and buy.symbol in bars
                    and key[0] > self._decision_days[sell.order_id]
                    and key[1] > sell.as_of
                    and (
                        sell.order_id not in self._post_close_orders
                        or all(self._post_close_bar(b) for b in bars.values())
                    )
                )
                assert sell.exact_quantity is not None
                quantity = Decimal(sell.exact_quantity)
                selected = None
                for key in common:
                    bars = candidates[key]
                    sell_bar, buy_bar = bars[sell.symbol], bars[buy.symbol]
                    sell_key = (sell.symbol, *key)
                    buy_key = (buy.symbol, *key)
                    sell_price = self.estimate_execution_price(side="SELL", price=sell_bar.close)
                    buy_price = self.estimate_execution_price(side="BUY", price=buy_bar.close)
                    if (
                        any(
                            not math.isfinite(b.close)
                            or b.close <= 0
                            or not math.isfinite(b.volume)
                            or b.volume <= 0
                            for b in (sell_bar, buy_bar)
                        )
                        or not math.isfinite(sell_price)
                        or sell_price <= 0
                        or not math.isfinite(buy_price)
                        or buy_price <= 0
                        or (sell_bar.limit_down is not None and sell_price <= sell_bar.limit_down)
                        or (
                            sell.type == "LIMIT"
                            and sell.price is not None
                            and sell_price < sell.price
                        )
                        or (buy_bar.limit_up is not None and buy_price >= buy_bar.limit_up)
                        or (buy.type == "LIMIT" and buy.price is not None and buy_price > buy.price)
                        or quantity > Decimal(str(self._bar_budgets[sell_key]))
                        or self._bar_budgets[buy_key] <= 0
                    ):
                        continue
                    selected = (sell_bar, buy_bar, sell_key, buy_key)
                    break
                if selected is None:
                    continue
                sell_bar, buy_bar, sell_key, buy_key = selected
                self._budgets[sell.symbol] = self._bar_budgets[sell_key]
                self._budgets[buy.symbol] = self._bar_budgets[buy_key]
                assert sell.exact_quantity is not None
                quantity = Decimal(sell.exact_quantity)
                price = self.estimate_execution_price(side="SELL", price=sell_bar.close)
                if (
                    (sell_bar.limit_down is not None and price <= sell_bar.limit_down)
                    or (sell.type == "LIMIT" and sell.price is not None and price < sell.price)
                    or quantity > Decimal(str(self._budgets[sell.symbol]))
                ):
                    yield self._cancel(sell, sell_bar.timestamp, "no fill at the bar")
                    yield self._cancel(buy, buy_bar.timestamp, "dependency unfilled")
                else:
                    try:
                        with localcontext() as context:
                            context.prec = 1000
                            fee = self._fee(
                                sell,
                                sell_bar,
                                price,
                                quantity,
                                FillSynthesisConfig(),
                                sell_bar.timestamp,
                            )
                            proceeds = quantity * Decimal(str(price)) - fee
                    except ValueError as exc:
                        yield self._cancel(sell, sell_bar.timestamp, str(exc))
                        yield self._cancel(buy, buy_bar.timestamp, "dependency unfilled")
                        self._held = [
                            c for c in self._held if c.order_id not in (buy_id, sell.order_id)
                        ]
                        del self._pairs[buy_id]
                        self._pair_bars.pop(buy_id, None)
                        continue
                    yield self._report(sell, ExecutionReportKind.PLACED, sell_bar.timestamp)
                    yield ExecutionReport.model_validate(
                        {
                            "report_id": f"{sell.order_id}_FILL",
                            "order_id": sell.order_id,
                            "kind": ExecutionReportKind.FILL,
                            "gateway_id": self.gateway_id,
                            "venue_clock": sell_bar.timestamp,
                            "price": price,
                            "quantity": float(quantity),
                            "exact_quantity": sell.exact_quantity,
                            "trading_day": sell_bar.trading_date,
                            "fee": float(fee),
                        }
                    )
                    self._terminal.add(sell.order_id)
                    self._fill_clock[sell.order_id] = sell_bar.timestamp
                    self._budgets[sell.symbol] -= float(quantity)
                    if proceeds <= 0:
                        yield self._cancel(buy, buy_bar.timestamp, "insufficient proceeds")
                    else:
                        try:
                            yield from self._match_cash_budget(buy, buy_bar, proceeds)
                        except ValueError as exc:
                            yield self._cancel(buy, buy_bar.timestamp, str(exc))
            if sell_key is not None and buy_key is not None:
                self._bar_budgets[sell_key] = self._budgets[sell.symbol]
                self._bar_budgets[buy_key] = self._budgets[buy.symbol]
            self._held = [c for c in self._held if c.order_id not in (buy_id, sell.order_id)]
            del self._pairs[buy_id]
            self._pair_bars.pop(buy_id, None)
        while deferred:
            waiting = []
            for command, bar in deferred:
                if self._ready(command, self._match_clock(bar)):
                    budget_key = (bar.symbol, bar.trading_date, bar.timestamp)
                    self._budgets[bar.symbol] = self._bar_budgets[budget_key]
                    if command.order_id in self._post_close_orders and (
                        not math.isfinite(bar.volume) or bar.volume <= 0
                    ):
                        yield self._cancel(command, bar.timestamp, "no fill at the bar")
                    else:
                        yield from self._match(command, bar)
                    self._bar_budgets[budget_key] = self._budgets[bar.symbol]
                else:
                    waiting.append((command, bar))
            if len(waiting) == len(deferred):
                break
            deferred = waiting
        for command, bar in deferred:
            yield self._cancel(command, bar.timestamp, "dependency unfilled")
        remaining = []
        for command in self._held:
            if command.order_id in self._cancelled:
                yield self._cancel(command, self._now(command), "cancelled by the order owner")
            else:
                remaining.append(command)
        self._held = remaining
        queued, self._queued = self._queued, []
        referenced = {
            ref
            for candidate in self._held + queued
            if candidate.order_id not in self._pairs
            for ref in (getattr(candidate, "funding_order_ids", None) or ())
        }
        invalid_sources = set(referenced)
        for candidate in self._held + queued:
            refs = getattr(candidate, "funding_order_ids", None)
            if (
                candidate.order_id not in self._pairs
                and refs
                and len(refs) == 1
                and refs[0] not in self._paired_sells
                and refs[0] not in conflicting_sources
            ):
                source = next((c for c in self._held + queued if c.order_id == refs[0]), None)
                if (
                    source is not None
                    and source.side == "SELL"
                    and source.quantity is not None
                    and getattr(source, "exact_quantity", None) is not None
                    and self._fill_timing == "next_close"
                    and source.as_of == candidate.as_of
                    and source.symbol != candidate.symbol
                    and not source.after
                    and not candidate.after
                    and self._synthesis is None
                    and self._bar_class == "daily"
                    and all(
                        c.order_id not in self._cancelled
                        and (c.type != "LIMIT" or c.price is not None)
                        and (bar := self._decision_bar(c)) is not None
                        and bar.timestamp == c.as_of
                        for c in (source, candidate)
                    )
                ):
                    self._pairs[candidate.order_id] = source
                    self._paired_sells.add(source.order_id)
                    invalid_sources.discard(source.order_id)
        for source in list(self._held):
            if source.order_id in invalid_sources:
                yield self._cancel(source, self._now(source), "invalid funding pair")
                self._held.remove(source)
        for pending_buy in list(self._held):
            refs = getattr(pending_buy, "funding_order_ids", None) or ()
            if pending_buy.order_id not in self._pairs and any(
                ref in invalid_sources and ref in self._seen for ref in refs
            ):
                self._held.remove(pending_buy)
                yield self._cancel(pending_buy, self._now(pending_buy), "invalid funding pair")
        for command in queued:
            yield self._report(
                command,
                ExecutionReportKind.RECEIVED,
                self._submitted_at.get(command.order_id, command.as_of),
            )
            if (
                command.order_id in invalid_sources
                or command.order_id in conflicting_buys
                or command.order_id in self._conflicting_sources
            ):
                self._terminal.add(command.order_id)
                yield self._report(
                    command,
                    ExecutionReportKind.REJECT,
                    command.as_of,
                    reason="invalid funding pair",
                )
            elif (
                command.quantity is None
                and command.order_id not in self._pairs
                and not (
                    (refs := getattr(command, "funding_order_ids", None))
                    and len(refs) == 1
                    and refs[0] not in self._seen
                    and self._synthesis is None
                    and self._bar_class == "daily"
                )
                and (getattr(command, "cash_budget", None) is None or self._synthesis is not None)
            ):
                self._terminal.add(command.order_id)
                yield self._report(
                    command,
                    ExecutionReportKind.REJECT,
                    command.as_of,
                    reason="unsupported amount order",
                )
            elif (
                getattr(command, "exact_quantity", None) is not None and self._synthesis is not None
            ):
                self._terminal.add(command.order_id)
                yield self._report(
                    command,
                    ExecutionReportKind.REJECT,
                    command.as_of,
                    reason="unsupported exact quantity synthesis",
                )
            elif command.type == "LIMIT" and command.price is None:
                self._terminal.add(command.order_id)
                yield self._report(
                    command,
                    ExecutionReportKind.REJECT,
                    command.as_of,
                    reason="limit order without a price",
                )
            elif command.order_id in self._cancelled:
                yield self._cancel(command, self._now(command), "cancelled by the order owner")
            elif self._fill_timing == "next_close" and self._bar_class != "daily":
                self._terminal.add(command.order_id)
                yield self._report(
                    command,
                    ExecutionReportKind.REJECT,
                    command.as_of,
                    reason="unsupported bar class",
                )
            elif self._fill_timing == "next_close":
                decision_bar = self._decision_bar(command)
                if decision_bar is None:
                    self._terminal.add(command.order_id)
                    yield self._report(
                        command, ExecutionReportKind.REJECT, command.as_of, reason="no bar at as_of"
                    )
                else:
                    self._decision_days[command.order_id] = decision_bar.trading_date
                    if decision_bar.timestamp != command.as_of:
                        self._post_close_orders.add(command.order_id)
                    self._held.append(command)
            elif self._fill_timing == "next_open":
                self._held.append(command)
            else:
                bar = self._bars.get(command.symbol)
                if bar is None or bar.timestamp != command.as_of:
                    self._terminal.add(command.order_id)
                    yield self._report(
                        command, ExecutionReportKind.REJECT, command.as_of, reason="no bar at as_of"
                    )
                else:
                    budget_key = (bar.symbol, bar.trading_date, bar.timestamp)
                    self._budgets[bar.symbol] = self._bar_budgets[budget_key]
                    if command.order_id in self._post_close_orders and (
                        not math.isfinite(bar.volume) or bar.volume <= 0
                    ):
                        yield self._cancel(command, bar.timestamp, "no fill at the bar")
                    else:
                        yield from self._match(command, bar)
                    self._bar_budgets[budget_key] = self._budgets[bar.symbol]
        if self._feed.ended and not suppress_window_end:
            self._window_ended = True
            held, self._held = self._held, []
            self._pairs.clear()
            self._pair_bars.clear()
            self._open_pairs.clear()
            self._open_bars.clear()
            for command in held:
                yield self._cancel(command, self._now(command), "window end")
