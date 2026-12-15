"""Regression tests for executable broker price validation.

Broker instructions must be validated independently of
the execution algorithm that constructs them.

No broker connectivity or production state is required.
"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sysbrokers.IB.client.ib_orders_client import ibOrdersClient
from syscore.exceptions import orderCannotBeModified
from sysexecution.orders.named_order_objects import missing_order
from sysexecution.orders.broker_orders import (
    limit_order_type,
    stop_loss_order_type,
    market_order_type,
)
from sysexecution.trade_qty import tradeQuantity


def make_client():
    ib = Mock()

    client = ibOrdersClient(
        ibconnection=SimpleNamespace(ib=ib),
        log=Mock(),
    )

    return client, ib


INVALID_PRICES = [
    None,
    float("nan"),
    float("inf"),
    float("-inf"),
]


@pytest.mark.parametrize(
    "order_type",
    [limit_order_type, stop_loss_order_type],
    ids=["limit", "stop"],
)
@pytest.mark.parametrize("price", INVALID_PRICES)
def test_invalid_required_price_rejected(order_type, price):
    client, ib = make_client()

    result = client._build_ib_order(
        trade_list=tradeQuantity([-1]),
        order_type=order_type,
        limit_price=price,
    )

    assert result is missing_order
    ib.placeOrder.assert_not_called()


@pytest.mark.parametrize("price", [675.0, 0.0, -10.0])
def test_finite_limit_price_preserved(price):
    client, ib = make_client()

    result = client._build_ib_order(
        trade_list=tradeQuantity([-1]),
        order_type=limit_order_type,
        limit_price=price,
    )

    assert result is not missing_order
    assert result.lmtPrice == price


def test_market_order_does_not_require_price():
    client, ib = make_client()

    result = client._build_ib_order(
        trade_list=tradeQuantity([-1]),
        order_type=market_order_type,
        limit_price=None,
    )

    assert result is not missing_order
    assert result.orderType == "MKT"


@pytest.mark.parametrize("what_if", [False, True])
def test_failed_order_construction_never_reaches_ib(what_if):
    client, ib = make_client()

    client.ib_futures_contract_with_legs = Mock(
        return_value=SimpleNamespace(ibcontract=Mock())
    )

    client._build_ib_order = Mock(
        return_value=missing_order
    )

    result = client.broker_submit_order(
        futures_contract_with_ib_data=Mock(),
        trade_list=tradeQuantity([-1]),
        order_type=limit_order_type,
        limit_price=None,
        what_if=what_if,
    )

    ib.placeOrder.assert_not_called()
    ib.whatIfOrder.assert_not_called()
    assert result is missing_order


@pytest.mark.parametrize("price", INVALID_PRICES)
def test_invalid_amendment_preserves_original_order(price):
    client, ib = make_client()

    original_order = SimpleNamespace(lmtPrice=676.0)

    contract_with_legs = SimpleNamespace(
        ibcontract=Mock()
    )

    with pytest.raises(orderCannotBeModified):
        client.modify_limit_price_given_original_objects(
            original_order_object=original_order,
            original_contract_object_with_legs=contract_with_legs,
            new_limit_price=price,
        )

    assert original_order.lmtPrice == 676.0
    ib.placeOrder.assert_not_called()


def test_valid_amendment_reaches_broker():
    client, ib = make_client()

    original_order = SimpleNamespace(lmtPrice=676.0)
    contract_with_legs = SimpleNamespace(
        ibcontract=Mock()
    )

    client.modify_limit_price_given_original_objects(
        original_order_object=original_order,
        original_contract_object_with_legs=contract_with_legs,
        new_limit_price=674.0,
    )

    assert original_order.lmtPrice == 674.0

    ib.placeOrder.assert_called_once_with(
        contract_with_legs.ibcontract,
        original_order,
    )
