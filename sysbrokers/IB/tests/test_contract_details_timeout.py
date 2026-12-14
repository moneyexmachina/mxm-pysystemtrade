import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from ib_async import IB, Future, ContractDetails

from sysbrokers.IB.client.ib_client import (
    ibClient,
    CONTRACT_DETAILS_TIMEOUT_SECONDS,
)


def make_contract():
    return Future(
        conId=101,
        symbol="ES",
        exchange="CME",
        currency="USD",
        multiplier="50",
        lastTradeDateOrContractMonth="20270319",
    )


def make_client(previous_timeout):
    ib = Mock()
    ib.RequestTimeout = previous_timeout

    client = ibClient(
        ibconnection=SimpleNamespace(ib=ib),
        log=Mock(),
    )
    return client, ib


@pytest.mark.parametrize(
    "previous_timeout, expected_timeout",
    [
        (0, CONTRACT_DETAILS_TIMEOUT_SECONDS),
        (10, 10),
        (60, 60),
        (120, CONTRACT_DETAILS_TIMEOUT_SECONDS),
    ],
)
def test_metadata_timeout_is_bounded_and_restored(
    previous_timeout, expected_timeout
):
    client, ib = make_client(previous_timeout)
    contract = make_contract()
    details = ContractDetails(
        contract=contract,
        validExchanges="CME",
    )

    def request(contract_pattern):
        assert ib.RequestTimeout == expected_timeout
        return [details]

    ib.reqContractDetails.side_effect = request

    assert client.get_contract_details(contract) is details
    assert ib.RequestTimeout == previous_timeout
    assert ib.reqContractDetails.call_count == 1


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("Metadata request timed out"),
        ConnectionError("Broker disconnected"),
        RuntimeError("Unexpected broker failure"),
    ],
)
def test_failure_propagates_and_timeout_is_restored(error):
    client, ib = make_client(0)

    def request(contract_pattern):
        assert (
            ib.RequestTimeout
            == CONTRACT_DETAILS_TIMEOUT_SECONDS
        )
        raise error

    ib.reqContractDetails.side_effect = request

    with pytest.raises(type(error)) as caught:
        client.get_contract_details(make_contract())

    assert caught.value is error
    assert ib.RequestTimeout == 0
    assert ib.reqContractDetails.call_count == 1


def test_timeout_does_not_populate_identity_cache():
    client, ib = make_client(0)

    ib.reqContractDetails.side_effect = TimeoutError(
        "Metadata request timed out"
    )

    with pytest.raises(TimeoutError):
        client.broker_identity_for_contract(make_contract())

    assert not client.cache.store
    assert ib.RequestTimeout == 0
    assert ib.reqContractDetails.call_count == 1


def test_native_ib_timeout_interrupts_pending_request(monkeypatch):
    # Exercise the installed ib_async synchronous timeout mechanism
    # without connecting to IB Gateway or sending any API requests.
    import sysbrokers.IB.client.ib_client as module

    monkeypatch.setattr(
        module, "CONTRACT_DETAILS_TIMEOUT_SECONDS", 0.05
    )

    ib = IB()
    ib.RequestTimeout = 0

    async def pending_request(contract):
        await asyncio.sleep(10)

    monkeypatch.setattr(
        ib, "reqContractDetailsAsync", pending_request
    )

    client = ibClient(
        ibconnection=SimpleNamespace(ib=ib),
        log=Mock(),
    )

    with pytest.raises(TimeoutError):
        client.get_contract_details(make_contract())

    assert ib.RequestTimeout == 0


@pytest.mark.parametrize(
    "method_name, expected_result",
    [
        ("ib_get_min_tick_size", 0.25),
        ("ib_get_price_magnifier", 1),
        ("ib_get_contract_details", None),
    ],
)
def test_contract_client_metadata_requests_are_bounded(
    method_name, expected_result
):
    from sysbrokers.IB.client.ib_contracts_client import (
        ibContractsClient,
    )

    ib = Mock()
    ib.RequestTimeout = 0

    client = ibContractsClient(
        ibconnection=SimpleNamespace(ib=ib),
        log=Mock(),
    )

    contract = make_contract()
    contract.includeExpired = True

    details = ContractDetails(
        contract=contract,
        validExchanges="CME",
        minTick=0.25,
        priceMagnifier=1,
    )

    client.ib_futures_contract = Mock(return_value=contract)

    internal_contract = Mock()
    internal_contract.log_attributes.return_value = {}

    def request(contract_pattern):
        assert (
            ib.RequestTimeout
            == CONTRACT_DETAILS_TIMEOUT_SECONDS
        )
        assert contract_pattern is contract
        assert contract_pattern.includeExpired is True
        return [details]

    ib.reqContractDetails.side_effect = request

    result = getattr(client, method_name)(internal_contract)

    if method_name == "ib_get_contract_details":
        assert result is details
    else:
        assert result == expected_result

    assert ib.RequestTimeout == 0
    assert ib.reqContractDetails.call_count == 1
    assert contract.includeExpired is True


@pytest.mark.parametrize(
    "method_name",
    [
        "ib_get_min_tick_size",
        "ib_get_price_magnifier",
        "ib_get_contract_details",
    ],
)
def test_contract_client_metadata_timeout_propagates(method_name):
    from sysbrokers.IB.client.ib_contracts_client import (
        ibContractsClient,
    )

    ib = Mock()
    ib.RequestTimeout = 0

    client = ibContractsClient(
        ibconnection=SimpleNamespace(ib=ib),
        log=Mock(),
    )

    client.ib_futures_contract = Mock(
        return_value=make_contract()
    )

    internal_contract = Mock()
    internal_contract.log_attributes.return_value = {}

    error = TimeoutError("Metadata request timed out")

    def request(contract_pattern):
        assert (
            ib.RequestTimeout
            == CONTRACT_DETAILS_TIMEOUT_SECONDS
        )
        raise error

    ib.reqContractDetails.side_effect = request

    with pytest.raises(TimeoutError) as caught:
        getattr(client, method_name)(internal_contract)

    assert caught.value is error
    assert ib.RequestTimeout == 0
    assert ib.reqContractDetails.call_count == 1
