import pytest

from ib_async import Future

from sysbrokers.IB.ib_contracts import (
    _is_vix_symbol_monthly,
    resolve_multiple_expiries_for_VIX,
)


@pytest.mark.parametrize(
    "symbol, expected",
    [
        ("VXF7", True),
        ("VXG7", True),
        ("VX01F7", False),
        ("VX02F7", False),
        ("VX047", False),
    ],
)
def test_vix_symbol_classification(symbol, expected):
    assert _is_vix_symbol_monthly(symbol) is expected


@pytest.mark.parametrize(
    "symbol",
    [
        "",
        "UNKNOWN",
        "VX04",
        "VXF7INVALID",
        "VX047INVALID",
    ],
)
def test_unrecognised_vix_symbol_raises(symbol):
    with pytest.raises(Exception, match="not recognised"):
        _is_vix_symbol_monthly(symbol)


def test_resolve_january_2027_monthly_vix():
    # Actual IB contract definitions observed on 8 December 2026.
    contracts = [
        Future(
            conId=949460962,
            localSymbol="VX01F7",
            lastTradeDateOrContractMonth="20270106",
            tradingClass="VX01",
        ),
        Future(
            conId=951459871,
            localSymbol="VX02F7",
            lastTradeDateOrContractMonth="20270113",
            tradingClass="VX02",
        ),
        Future(
            conId=875284917,
            localSymbol="VXF7",
            lastTradeDateOrContractMonth="20270120",
            tradingClass="VX",
        ),
        Future(
            conId=953078481,
            localSymbol="VX047",
            lastTradeDateOrContractMonth="20270127",
            tradingClass="VX04",
        ),
    ]

    resolved = resolve_multiple_expiries_for_VIX(contracts)

    assert resolved is contracts[2]
    assert resolved.conId == 875284917


def test_vix_resolution_without_monthly_contract_raises():
    contracts = [
        Future(localSymbol="VX01F7"),
        Future(localSymbol="VX047"),
    ]

    with pytest.raises(
        Exception, match="Can't find a unique monthly expiry"
    ):
        resolve_multiple_expiries_for_VIX(contracts)


def test_vix_resolution_with_multiple_monthly_contracts_raises():
    contracts = [
        Future(localSymbol="VXF7"),
        Future(localSymbol="VXG7"),
    ]

    with pytest.raises(
        Exception, match="Can't find a unique monthly expiry"
    ):
        resolve_multiple_expiries_for_VIX(contracts)
