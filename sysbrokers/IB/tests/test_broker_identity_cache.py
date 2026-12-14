from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from ib_async import Future, ContractDetails

from sysbrokers.IB.client.ib_client import ibClient
from syscore.exceptions import missingContract


def make_contract(con_id=101, exchange="CME"):
    return Future(
        conId=con_id,
        symbol="ES",
        exchange=exchange,
        currency="USD",
        multiplier="50",
        lastTradeDateOrContractMonth="20270319",
    )


def make_details(con_id=101, exchange="CME"):
    return ContractDetails(
        contract=make_contract(con_id, exchange),
        validExchanges=exchange,
    )


def make_client(responses):
    ib = Mock()
    ib.RequestTimeout = 0
    ib.reqContractDetails.return_value = responses

    client = ibClient(
        ibconnection=SimpleNamespace(ib=ib),
        log=Mock(),
    )

    return client, ib


def test_repeated_qualified_identity_uses_one_request():
    client, ib = make_client([make_details()])
    contract = make_contract()

    first = client.broker_identity_for_contract(contract)
    second = client.broker_identity_for_contract(contract)

    assert first == second
    assert first is not second
    assert first.ib_code == "ES"
    assert first.ib_multiplier == 50.0
    assert first.ib_exchange == "CME"
    assert first.ib_valid_exchange == "CME"
    assert ib.reqContractDetails.call_count == 1


def test_equivalent_contract_objects_share_cache_entry():
    client, ib = make_client([make_details()])

    first = client.broker_identity_for_contract(make_contract())
    second = client.broker_identity_for_contract(make_contract())

    assert first == second
    assert ib.reqContractDetails.call_count == 1


def test_different_contract_ids_are_resolved_separately():
    client, ib = make_client([make_details(101)])
    client.broker_identity_for_contract(make_contract(101))

    ib.reqContractDetails.return_value = [make_details(102)]
    client.broker_identity_for_contract(make_contract(102))

    assert ib.reqContractDetails.call_count == 2


def test_different_exchange_contexts_are_resolved_separately():
    client, ib = make_client([make_details(exchange="CME")])
    client.broker_identity_for_contract(make_contract(exchange="CME"))

    ib.reqContractDetails.return_value = [
        make_details(exchange="GLOBEX")
    ]
    client.broker_identity_for_contract(
        make_contract(exchange="GLOBEX")
    )

    assert ib.reqContractDetails.call_count == 2


def test_unqualified_contract_is_not_cached():
    client, ib = make_client([make_details()])

    for _ in range(2):
        client.broker_identity_for_contract(make_contract(0))

    assert ib.reqContractDetails.call_count == 2
    assert not client.cache.store


def test_missing_response_is_not_cached():
    client, ib = make_client([])

    for _ in range(2):
        with pytest.raises(missingContract):
            client.broker_identity_for_contract(make_contract())

    assert ib.reqContractDetails.call_count == 2
    assert not client.cache.store


def test_ambiguous_response_preserves_native_behaviour():
    client, ib = make_client([
        make_details(101),
        make_details(102),
    ])

    for _ in range(2):
        identity = client.broker_identity_for_contract(
            make_contract()
        )
        assert identity.ib_code == "ES"

    assert ib.reqContractDetails.call_count == 2
    assert client.log.critical.call_count == 2
    assert not client.cache.store


def test_mismatched_returned_conid_is_not_cached():
    client, ib = make_client([make_details(999)])

    for _ in range(2):
        identity = client.broker_identity_for_contract(
            make_contract(101)
        )
        assert identity.ib_code == "ES"

    assert ib.reqContractDetails.call_count == 2
    assert not client.cache.store


def test_transient_api_exception_allows_subsequent_retry():
    client, ib = make_client([make_details()])

    ib.reqContractDetails.side_effect = [
        ConnectionError("Temporary disconnect"),
        [make_details()],
    ]

    with pytest.raises(ConnectionError):
        client.broker_identity_for_contract(make_contract())

    assert not client.cache.store

    client.broker_identity_for_contract(make_contract())
    client.broker_identity_for_contract(make_contract())

    assert ib.reqContractDetails.call_count == 2


def test_ambiguous_response_can_be_resolved_later():
    client, ib = make_client([])

    ib.reqContractDetails.side_effect = [
        [make_details(101), make_details(102)],
        [make_details(101)],
    ]

    for _ in range(3):
        client.broker_identity_for_contract(make_contract())

    assert ib.reqContractDetails.call_count == 2
    assert len(client.cache.store) == 1


def test_returned_identity_mutation_does_not_corrupt_cache():
    client, ib = make_client([make_details()])

    first = client.broker_identity_for_contract(make_contract())
    first.ib_code = "CORRUPTED"

    second = client.broker_identity_for_contract(make_contract())

    assert second.ib_code == "ES"
    assert ib.reqContractDetails.call_count == 1


def test_cache_is_local_to_client_instance():
    first_client, first_ib = make_client([make_details()])
    second_client, second_ib = make_client([make_details()])

    first_client.broker_identity_for_contract(make_contract())
    second_client.broker_identity_for_contract(make_contract())

    assert first_ib.reqContractDetails.call_count == 1
    assert second_ib.reqContractDetails.call_count == 1


def test_general_contract_details_remain_uncached():
    client, ib = make_client([make_details()])

    client.broker_identity_for_contract(make_contract())

    for _ in range(2):
        client.get_contract_details(make_contract())

    assert ib.reqContractDetails.call_count == 3


def test_identity_resolution_preserves_include_expired_semantics():
    client, ib = make_client([make_details()])

    first = make_contract()
    first.includeExpired = True
    client.broker_identity_for_contract(first)

    second = make_contract()
    second.includeExpired = True
    client.broker_identity_for_contract(second)

    assert first.includeExpired is False
    assert second.includeExpired is False
    assert ib.reqContractDetails.call_count == 1
