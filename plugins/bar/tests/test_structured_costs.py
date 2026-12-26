from dataclasses import dataclass
from datetime import UTC, date, datetime

import pytest
from joseph_trading_gw_bar import FillSynthesisConfig

from .test_fill_synthesis import run
from .test_placement import command


@pytest.mark.parametrize(
    ("options", "fee", "price"),
    [
        ({}, 6.10, 105.0),
        ({"commission_bp": 5.01}, 1.05, 105.0),
        ({"commission_bp": 5.01, "round_fees": False}, 1.0521, 105.0),
        ({"commission_bp": 0}, 0, 105.0),
        ({"commission_bp": 20, "slippage_bp": 100}, 4.24, 106.05),
    ],
)
def test_fee_policy_and_fill_agree(options, fee, price):
    from joseph_trading_gw import open_session, validate_gateway_params

    from .test_placement import Bar, Feed

    effective = validate_gateway_params("NaiveBarGateway", options | {"fill_timing": "same_close"})
    assert effective["commission_bp"] == options.get("commission_bp")
    assert effective["commission_source"] == (
        "params" if "commission_bp" in options else "execution-costs"
    )
    assert effective["slippage_bp"] == options.get("slippage_bp", 0)
    feed = Feed()
    session = open_session(
        "NaiveBarGateway", feed=feed, cost_inputs=Costs(), **options, fill_timing="same_close"
    )
    bar = Bar()
    assert session.estimate_execution_price(side="BUY", price=bar.close) == pytest.approx(price)
    assert session.estimate_execution_price(side="SELL", price=bar.close) == pytest.approx(
        2 * bar.close - price
    )
    feed.push(bar)
    assert list(session.reports()) == []
    assert (
        session.estimate_opening_fee(
            symbol=bar.symbol,
            trading_day=bar.trading_date,
            at=bar.timestamp,
            price=price,
            quantity=2,
        )
        == fee
    )
    assert list(session.reports()) == []
    session.submit(command(quantity=2))
    fills = [r for r in session.reports() if r.kind == "fill"]
    assert len(fills) == 1
    assert fills[0].price == pytest.approx(price)
    assert fills[0].fee == fee


@pytest.mark.parametrize(
    "bad",
    [
        {"commission_bp": True},
        {"commission_bp": None},
        {"commission_bp": 10000},
        {"slippage_bp": float("nan")},
        {"slippage_bp": -1},
        {"slippage_bp": "0"},
        {"participation": 1.1},
        {"participation": False},
        {"participation": None},
        {"feed": "hidden"},
        {"cost_inputs": {}},
        {"unknown": "hidden"},
    ],
)
def test_invalid_gateway_configuration_rejected_before_data_access(bad):
    from joseph_trading_gw import validate_gateway_params

    with pytest.raises((TypeError, ValueError)) as exc:
        validate_gateway_params("NaiveBarGateway", bad)
    assert "hidden" not in str(exc.value)


@dataclass(frozen=True)
class Record:
    symbol: str
    trading_date: date
    known_at: datetime
    rate: float = 0.001
    fixed_per_lot: float = 2
    multiplier: float = 10
    close_rate: float | None = None
    close_today_rate: float | None = None
    close_fixed_per_lot: float | None = None
    close_today_fixed_per_lot: float | None = None


class Costs:
    def cost(self, symbol, trading_day, at):
        return Record(symbol, trading_day, at)


@pytest.mark.parametrize(
    ("settings", "fees"),
    [({}, [2.50, 3.10]), ({"commission_bp": 0}, [0, 0]), ({"commission_bp": 20}, [2.0, 2.2])],
)
def test_roll_closes_and_opens_are_charged_once_each(settings, fees):
    from joseph_trading_gw import open_session

    from .test_placement import Bar, Feed

    class Schedule:
        def cost(self, symbol, trading_day, at):
            return Record(symbol, trading_day, at, close_rate=0.0005)

    feed = Feed()
    session = open_session(
        "NaiveBarGateway", feed=feed, cost_inputs=Schedule(), **settings, fill_timing="same_close"
    )
    feed.push(Bar(symbol="FRONT", close=100))
    feed.push(Bar(symbol="NEXT", close=110))
    assert list(session.reports()) == []
    session.submit(command("exit", symbol="FRONT", quantity=1, side="SELL", offset="CLOSE"))
    session.submit(command("entry", symbol="NEXT", quantity=1, after=("exit",)))
    fills = [r for r in session.reports() if r.kind == "fill"]
    assert [r.order_id for r in fills] == ["exit", "entry"]
    assert [r.fee for r in fills] == fees
    assert list(session.reports()) == []


def test_explicit_zero_still_requires_eligible_cost_record():
    from joseph_trading_gw import open_session

    from .test_placement import Bar, Feed

    class Missing:
        def cost(self, symbol, trading_day, at):
            return None

    feed = Feed()
    session = open_session(
        "NaiveBarGateway",
        feed=feed,
        cost_inputs=Missing(),
        commission_bp=0,
        fill_timing="same_close",
    )
    feed.push(Bar())
    assert list(session.reports()) == []
    session.submit(command(quantity=1))
    with pytest.raises(ValueError, match="missing or mismatched cost"):
        list(session.reports())


def test_conflicting_slippage_units_rejected():
    from joseph_trading_gw import open_session

    from .test_placement import Feed

    with pytest.raises(ValueError, match="one slippage unit"):
        open_session(
            "NaiveBarGateway",
            feed=Feed(),
            cost_inputs=Costs(),
            slippage=0,
            slippage_bp=0,
            fill_timing="same_close",
        )


def test_estimate_observes_synthetic_fee_precision():
    from joseph_trading_gw import open_session

    from .test_placement import Bar, Feed

    feed = Feed()
    session = open_session(
        "NaiveBarGateway",
        feed=feed,
        cost_inputs=Costs(),
        commission_bp=1,
        synthesis=FillSynthesisConfig(fee_decimals=3),
        fill_timing="same_close",
    )
    bar = Bar()
    feed.push(bar)
    assert list(session.reports()) == []
    estimate = session.estimate_opening_fee(
        symbol=bar.symbol,
        trading_day=bar.trading_date,
        at=bar.timestamp,
        price=bar.close,
        quantity=1,
    )
    session.submit(command(quantity=1))
    (fill,) = [r for r in session.reports() if r.kind == "fill"]
    assert fill.fee == 0.105 == estimate


def test_combined_rate_and_fixed_cost():
    fills = run(FillSynthesisConfig(), order=command(quantity=2), costs=Costs())
    assert fills[0].fee == 6.10


@pytest.mark.parametrize("naive", [False, True])
def test_opening_fee_estimate_matches_fill_without_side_effects(naive):
    from joseph_trading_gw_bar import BarGateway

    from .test_placement import Bar, Feed

    feed = Feed()
    bar = Bar()

    class AwareCosts:
        def cost(self, symbol, trading_day, at):
            return Record(symbol, trading_day, bar.timestamp.replace(tzinfo=UTC))

    actual = run(FillSynthesisConfig(), bar=bar, costs=Costs())[0]
    gateway = BarGateway(feed, cost_inputs=AwareCosts(), fill_timing="same_close")
    estimate = gateway.estimate_opening_fee(
        symbol=bar.symbol,
        trading_day=bar.trading_date,
        at=bar.timestamp.replace(tzinfo=None) if naive else bar.timestamp,
        price=bar.close,
        quantity=actual.quantity,
    )
    assert estimate == actual.fee
    assert list(gateway.poll()) == []


def test_close_overrides_and_fallbacks():
    from dataclasses import replace

    import pytest

    class CloseCosts:
        def __init__(self, **changes):
            self.changes = changes

        def cost(self, symbol, trading_day, at):
            return replace(Record(symbol, trading_day, at), **self.changes)

    for offset, expected in (
        ("OPEN", 6.1),
        ("CLOSE", 3.05),
        ("CLOSE_YESTERDAY", 3.05),
        ("CLOSE_TODAY", 2.0),
    ):
        fills = run(
            FillSynthesisConfig(),
            order=command(quantity=2, offset=offset),
            costs=CloseCosts(close_rate=0.0005, close_fixed_per_lot=1, close_today_rate=0),
        )
        assert fills[0].fee == pytest.approx(expected)


def test_invalid_and_future_records_fail_closed():
    from dataclasses import replace
    from datetime import timedelta

    import pytest

    class BadCosts:
        def __init__(self, **changes):
            self.changes = changes

        def cost(self, symbol, trading_day, at):
            return replace(Record(symbol, trading_day, at), **self.changes)

    for changes in (
        {"symbol": "OTHER"},
        {"trading_date": date(2020, 1, 1)},
        {"rate": -1},
        {"fixed_per_lot": float("nan")},
        {"multiplier": 0},
        {"known_at": datetime(2026, 1, 1, 9, 30) + timedelta(seconds=1)},
    ):
        with pytest.raises(ValueError):
            run(FillSynthesisConfig(), costs=BadCosts(**changes))


def bound_session(resolver, *, rates=None, **settings):
    from joseph_trading_gw import open_session

    from .test_placement import Bar, Feed

    class Schedule:
        def cost(self, symbol, trading_day, at):
            return Record(
                symbol,
                trading_day,
                at,
                rate=0,
                fixed_per_lot=1,
                **(rates or {"close_fixed_per_lot": 2, "close_today_fixed_per_lot": 20}),
            )

    feed = Feed()
    session = open_session(
        "NaiveBarGateway", feed=feed, cost_inputs=Schedule(), **settings, fill_timing="same_close"
    )
    assert session.bind_fill_economics(resolver) is True
    feed.push(Bar())
    assert list(session.reports()) == []
    return session


@pytest.mark.parametrize(
    ("offset", "today", "fee"),
    [
        ("OPEN", 0, 2),
        ("CLOSE_YESTERDAY", 0, 4),
        ("CLOSE_TODAY", 2, 40),
        ("CLOSE", 0, 4),
        ("CLOSE", 1, 22),
        ("CLOSE", 2, 40),
    ],
)
def test_bound_fill_uses_actual_quantity(offset, today, fee):
    calls = []

    def resolve(**kwargs):
        calls.append(kwargs)
        return today

    session = bound_session(resolve, participation=0.2)
    session.submit(command(quantity=3, side="SELL", offset=offset))
    fills = [r for r in session.reports() if r.kind == "fill"]
    assert [(r.quantity, r.fee) for r in fills] == [(2, fee)]
    assert calls == [
        {
            "symbol": "ABC",
            "side": "SELL",
            "offset": offset,
            "trading_day": date(2026, 1, 1),
            "quantity": 2,
            "multiplier": 10,
        }
    ]


@pytest.mark.parametrize(
    ("settings", "fee"),
    [
        ({"rates": {"close_fixed_per_lot": 0.004, "close_today_fixed_per_lot": 0.003}}, 0.01),
        (
            {
                "rates": {
                    "close_rate": 0.001,
                    "close_fixed_per_lot": 2,
                    "close_today_fixed_per_lot": 0,
                }
            },
            4.1,
        ),
        ({"rates": {"close_rate": 0.001, "close_fixed_per_lot": 2, "close_today_rate": 0}}, 5.05),
        ({"commission_bp": 0}, 0),
        ({"commission_bp": 20}, 4.2),
    ],
)
def test_mixed_close_rounds_once_after_fallbacks_and_overrides(settings, fee):
    session = bound_session(lambda **kwargs: 1, **settings)
    session.submit(command(quantity=2, offset="CLOSE"))
    assert [r.fee for r in session.reports() if r.kind == "fill"] == [fee]


def test_synthetic_close_resolves_each_fill_after_owner_applies_previous_fill():
    fees = []
    session = bound_session(
        lambda **kwargs: 0 if not fees else 1, synthesis=FillSynthesisConfig(fills_per_bar=2)
    )
    session.submit(command(quantity=2, offset="CLOSE"))
    for report in session.reports():
        if report.kind == "fill":
            fees.append(report.fee)
    assert fees == [2, 20]
    assert session.bind_fill_economics(None)
    session.submit(command("next", quantity=2, offset="CLOSE"))
    assert [r.fee for r in session.reports() if r.kind == "fill"] == [2, 2]


@pytest.mark.parametrize(
    ("offset", "bad"),
    [
        ("OPEN", 1),
        ("CLOSE_YESTERDAY", 1),
        ("CLOSE_TODAY", 0),
        *(("CLOSE", value) for value in (-1, 3, True, None, "1", float("nan"), float("inf"))),
    ],
)
def test_invalid_resolution_fails_before_fill(offset, bad):
    session = bound_session(lambda **kwargs: bad, commission_bp=0)
    session.submit(command(quantity=2, offset=offset))
    with pytest.raises(ValueError, match="close-today quantity"):
        for report in session.reports():
            assert report.kind != "fill"


@pytest.mark.parametrize("invalid", [None, 0, 1, "false"])
def test_round_fees_requires_a_boolean(invalid):
    from joseph_trading_gw import validate_gateway_params

    with pytest.raises(ValueError, match="round_fees"):
        validate_gateway_params(
            "NaiveBarGateway", {"round_fees": invalid, "fill_timing": "same_close"}
        )


def test_purchase_review_rejects_without_consuming_volume_or_satisfying_dependency():
    calls = []

    class Resolver:
        def __call__(self, **kwargs):
            return 0

        def review_purchase(self, **kwargs):
            calls.append(kwargs)
            return "insufficient funds" if kwargs["order_id"] == "first" else None

    session = bound_session(Resolver(), participation=0.2, slippage_bp=100)
    assert session.supports_purchase_review() is True
    session.submit(command("first", quantity=2))
    session.submit(command("dependent", quantity=2, after=["first"]))
    session.submit(command("second", quantity=2))
    reports = list(session.reports())
    assert [(r.order_id, r.kind.value) for r in reports if r.kind.value != "received"] == [
        ("first", "cancel"),
        ("dependent", "cancel"),
        ("second", "placed"),
        ("second", "fill"),
    ]
    assert [c["order_id"] for c in calls] == ["first", "second"]
    assert calls[0]["price"] == pytest.approx(106.05)
    assert calls[0]["quantity"] == 2
    assert calls[0]["fee"] == 2


@pytest.mark.parametrize("result", [False, 1, ""])
def test_purchase_review_invalid_results_do_not_fill(result):
    class Resolver:
        def __call__(self, **kwargs):
            return 0

        def review_purchase(self, **kwargs):
            return result

    session = bound_session(Resolver())
    session.submit(command(quantity=2))
    with pytest.raises((TypeError, ValueError)):
        list(session.reports())


def test_purchase_review_exception_does_not_fill():
    class Resolver:
        def __call__(self, **kwargs):
            return 0

        def review_purchase(self, **kwargs):
            raise RuntimeError("review failed")

    session = bound_session(Resolver())
    session.submit(command(quantity=2))
    with pytest.raises(RuntimeError, match="review failed"):
        list(session.reports())


def test_purchase_review_capability_excludes_synthesis():
    session = bound_session(lambda **kwargs: 0, synthesis=FillSynthesisConfig(fills_per_bar=2))
    assert session.supports_purchase_review() is False


def test_purchase_review_observes_preceding_fill_before_next_review():
    applied = []
    observed = []

    class Resolver:
        def __call__(self, **kwargs):
            return 0

        def review_purchase(self, **kwargs):
            observed.append((kwargs["order_id"], list(applied)))

    session = bound_session(Resolver())
    session.submit(command("first", quantity=2))
    session.submit(command("second", quantity=2))
    for report in session.reports():
        if report.kind == "fill":
            applied.append(report.order_id)
    assert observed == [("first", []), ("second", ["first"])]
