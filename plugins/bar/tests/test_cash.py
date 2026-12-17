from datetime import date, datetime
from decimal import Decimal

import pytest
from joseph_trading_gw_bar.cash import CASH_GATEWAYS, CashBarGateway

ARGS = {
    "symbol": "ETF",
    "previous_day": date(2026, 1, 2),
    "day": date(2026, 1, 5),
    "close": Decimal("12.345"),
    "quantity": 10,
}


def test_registry_and_default_buy():
    from joseph_trading_gw import discover_cash_gateways

    assert discover_cash_gateways()["CashBarGateway"] is CashBarGateway
    assert CashBarGateway().effective_params == {
        "fill_timing": "next_close",
        "commission_bp": 5,
        "slippage_bp": 0,
        "commission_source": "default",
        "slippage_source": "default",
    }
    free = CashBarGateway(commission_bp=0)
    assert free.effective_params["commission_source"] == "params"
    assert free.quote(**ARGS) == (Decimal("123.45"), Decimal(0))
    assert CASH_GATEWAYS == {"CashBarGateway": CashBarGateway}
    assert CashBarGateway().quote(**ARGS) == (Decimal("123.45"), Decimal("0.061725"))


@pytest.mark.parametrize(
    ("quantity", "expected"),
    [
        (10, (Decimal("123.57345"), Decimal("0.2471469"))),
        (-10, (Decimal("-123.32655"), Decimal("0.2466531"))),
        (0, (Decimal(0), Decimal(0))),
    ],
)
def test_slippage_and_commission(quantity, expected):
    assert (
        CashBarGateway(commission_bp=20, slippage_bp=10).quote(**(ARGS | {"quantity": quantity}))
        == expected
    )


@pytest.mark.parametrize(
    "options",
    [
        {"fill_timing": "same_close"},
        {"commission_bp": -1},
        {"commission_bp": float("nan")},
        {"commission_bp": "5"},
        {"commission_bp": None},
        {"commission_bp": 10000},
        {"slippage_bp": -1},
        {"slippage_bp": 10000},
        {"slippage_bp": float("inf")},
    ],
)
def test_invalid_configuration(options):
    with pytest.raises((TypeError, ValueError)):
        CashBarGateway(**options)


@pytest.mark.parametrize(
    "overrides",
    [
        {"day": date(2026, 1, 2)},
        {"day": date(2026, 1, 1)},
        {"day": datetime(2026, 1, 5)},
        {"previous_day": "2026-01-02"},
        {"close": Decimal(0)},
        {"close": Decimal(-1)},
        {"close": Decimal("NaN")},
        {"close": Decimal("Infinity")},
        {"quantity": 1.5},
        {"quantity": True},
    ],
)
def test_invalid_quote(overrides):
    with pytest.raises((TypeError, ValueError)):
        CashBarGateway().quote(**(ARGS | overrides))
