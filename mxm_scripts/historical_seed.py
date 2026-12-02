
import argparse
import logging
from collections import Counter

import yaml

from sysdata.data_blob import dataBlob
from sysproduction.data.broker import dataBroker
from sysproduction.data.prices import diagPrices
from sysobjects.contracts import futuresContract
from syscore.dateutils import DAILY_PRICE_FREQ, HOURLY_FREQ

from sysinit.futures.seed_price_data_from_IB import (
    seed_price_data_for_contract_at_frequency,
)

from sysproduction.update_historical_prices import (
    write_merged_prices_for_contract,
)


parser = argparse.ArgumentParser()
parser.add_argument("--execute", action="store_true")
args = parser.parse_args()

FREQUENCIES = [HOURLY_FREQ, DAILY_PRICE_FREQ]

with open("systems/provided/mxm_v01/config.yaml") as f:
    universe = sorted(yaml.safe_load(f)["instrument_weights"])

stats = Counter()
contracts = []

with dataBlob(log_name="MXM-Historical-Seed") as data:
    logging.getLogger("pymongo").setLevel(logging.WARNING)

    broker = dataBroker(data)
    diag = diagPrices(data)

    instrument_data = data.broker_futures_instrument
    client = data.broker_futures_contract.ib_client

    # Discover nominal contract months.

    for i, code in enumerate(universe, 1):
        try:
            instrument = (
                instrument_data
                .get_futures_instrument_object_with_IB_data(code)
            )

            months = client.broker_get_futures_contract_month_list(
                instrument,
                allow_expired=True,
            )

            contracts.extend(
                (month, code) for month in months
            )

            print(
                f"DISCOVERY [{i}/{len(universe)}] "
                f"{code}: {len(months)} contracts",
                flush=True,
            )

            stats["discovered"] += len(months)

        except Exception as exc:
            stats["discovery_error"] += 1
            print(f"DISCOVERY ERROR {code}: {exc!r}")

    # Oldest nominal contracts first.

    contracts = sorted(set(contracts))

    print(f"\nTOTAL CONTRACTS: {len(contracts)}")

    store = diag.db_futures_contract_price_data

    for i, (month, code) in enumerate(contracts, 1):
        contract = futuresContract(code, month)
        label = f"[{i}/{len(contracts)}] {code}/{month}"

        changed = False

        for frequency in FREQUENCIES:
            try:
                existing = (
                    store.get_prices_at_frequency_for_contract_object(
                        contract,
                        frequency=frequency,
                    )
                )

                if len(existing) > 0:
                    stats["skipped_existing"] += 1
                    continue

                print(
                    f"MISSING {label} {frequency}",
                    flush=True,
                )

                stats["missing"] += 1

                if not args.execute:
                    continue

                seed_price_data_for_contract_at_frequency(
                    data=data,
                    contract_object=contract,
                    frequency=frequency,
                )

                collected = (
                    store.get_prices_at_frequency_for_contract_object(
                        contract,
                        frequency=frequency,
                    )
                )

                if len(collected) > 0:
                    changed = True
                    stats["stored"] += 1
                    print(f"STORED {label} {frequency}: {len(collected)}")
                else:
                    stats["empty"] += 1
                    print(f"EMPTY {label} {frequency}")

            except Exception as exc:
                stats["collection_error"] += 1
                print(f"ERROR {label} {frequency}: {exc!r}")

        if args.execute:
            try:
                merged = store.get_merged_prices_for_contract_object(
                    contract
                )

                if changed or len(merged) == 0:
                    write_merged_prices_for_contract(
                        data=data,
                        contract_object=contract,
                        list_of_frequencies=FREQUENCIES,
                    )

            except Exception as exc:
                stats["merge_error"] += 1
                print(f"MERGE ERROR {label}: {exc!r}")

print("\n=== SUMMARY ===")
for key, value in sorted(stats.items()):
    print(f"{key}: {value}")

print("\nCOMPLETE")

