from syscore.exceptions import missingData
from sysbrokers.IB.ib_futures_contract_price_data import (
    futuresContract,
)
from syscore.dateutils import DAILY_PRICE_FREQ, HOURLY_FREQ, Frequency
from sysdata.data_blob import dataBlob

from sysproduction.data.broker import dataBroker
from sysproduction.data.prices import updatePrices
from sysproduction.update_historical_prices import write_merged_prices_for_contract
from sysbrokers.IB.ib_futures_contracts_data import (
    ibFuturesContractData,
)
from sysbrokers.IB.ib_instruments_data import (
    ibFuturesInstrumentData,
)
def seed_price_data_from_IB(instrument_code):
    data = dataBlob()
    data_broker = dataBroker(data)

    ib_contract_data = data_broker.broker_futures_contract_data
    assert isinstance(ib_contract_data, ibFuturesContractData)

    ib_instrument_data = data_broker.broker_futures_instrument_data
    assert isinstance(ib_instrument_data, ibFuturesInstrumentData)
    
    instrument_with_ib_data = (
        ib_instrument_data.get_futures_instrument_object_with_IB_data(
            instrument_code
        )
    )

    contract_months = (
        ib_contract_data.ib_client
        .broker_get_futures_contract_month_list(
            instrument_with_ib_data,
            allow_expired=True,
        )
    )

    for contract_month in contract_months:
        contract_object = futuresContract(
            instrument_code, contract_month
        )

        seed_price_data_for_contract(
            data=data,
            contract_object=contract_object,
        )


def seed_price_data_for_contract(data: dataBlob, contract_object: futuresContract):
    log_attrs = {**contract_object.log_attributes(), "method": "temp"}

    list_of_frequencies = [HOURLY_FREQ, DAILY_PRICE_FREQ]
    for frequency in list_of_frequencies:
        data.log.debug("Getting data at frequency %s" % str(frequency), **log_attrs)
        seed_price_data_for_contract_at_frequency(
            data=data, contract_object=contract_object, frequency=frequency
        )

    data.log.debug("Writing merged data for %s" % str(contract_object), **log_attrs)
    write_merged_prices_for_contract(
        data, contract_object=contract_object, list_of_frequencies=list_of_frequencies
    )


def seed_price_data_for_contract_at_frequency(
    data: dataBlob, contract_object: futuresContract, frequency: Frequency
):
    data_broker = dataBroker(data)
    update_prices = updatePrices(data)
    log_attrs = {**contract_object.log_attributes(), "method": "temp"}

    try:
        prices = (
            data_broker.get_prices_at_frequency_for_potentially_expired_contract_object(
                contract_object, frequency=frequency
            )
        )
    except missingData:
        data.log.warning(
            "Error getting data for %s" % str(contract_object),
            **log_attrs,
        )
        return None

    data.log.debug(
        "Got %d lines of prices for %s" % (len(prices), str(contract_object)),
        **log_attrs,
    )

    if len(prices) == 0:
        data.log.warning(
            "No price data for %s" % str(contract_object),
            **log_attrs,
        )
    else:
        update_prices.overwrite_prices_at_frequency_for_contract(
            contract_object=contract_object, frequency=frequency, new_prices=prices
        )


if __name__ == "__main__":
    print("Get initial price data from IB")
    instrument_code = input("Instrument code? <return to abort> ")
    if instrument_code == "":
        exit()

    seed_price_data_from_IB(instrument_code)
