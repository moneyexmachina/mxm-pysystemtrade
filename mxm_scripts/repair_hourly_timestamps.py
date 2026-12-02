
import argparse
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from ib_async import util

from syscore.dateutils import DAILY_PRICE_FREQ, HOURLY_FREQ
from sysdata.data_blob import dataBlob
from sysobjects.contracts import futuresContract
from sysobjects.futures_per_contract_prices import futuresContractPrices
from sysproduction.data.broker import dataBroker
from sysproduction.data.prices import diagPrices, updatePrices
from sysproduction.update_historical_prices import (
    write_merged_prices_for_contract,
)


parser = argparse.ArgumentParser()
parser.add_argument("--execute", action="store_true")
args = parser.parse_args()

run_id = datetime.now(timezone.utc).strftime(
    "%Y%m%dT%H%M%S%fZ"
)

output = (
    Path.home() / "logs"
    / "mxm_timestamp_repair" / run_id
)

output.mkdir(parents=True, exist_ok=False)

CLOSING_OFFSET = pd.Timedelta(hours=23)

PRICE_COLUMNS = [
    "OPEN", "HIGH", "LOW", "FINAL", "VOLUME"
]


def reconstruct(prices):
    df = pd.DataFrame(prices).copy()
    index = pd.DatetimeIndex(df.index)

    if df.empty:
        return df, 0, []

    days = index.normalize()

    if not days.is_monotonic_increasing:
        raise ValueError("Calendar dates are out of order")

    if index.hasnans or index.tz is not None:
        raise ValueError("Unexpected timestamp representation")

    day_series = pd.Series(days)

    first = day_series.ne(day_series.shift()).to_numpy()
    last = day_series.ne(day_series.shift(-1)).to_numpy()

    at_23 = index == days + CLOSING_OFFSET

    # A 23:00 observation at the beginning of a day
    # containing other observations was originally midnight.
    repair_mask = at_23 & first & ~last

    # A solitary 23:00 observation is not distinguishable
    # from a legitimate 23:00 bar.
    ambiguous_mask = at_23 & first & last

    corrected_index = index.where(
        ~repair_mask, days
    )

    df.index = corrected_index
    df.index.name = prices.index.name

    if not df.index.is_monotonic_increasing:
        raise ValueError("Unresolved chronological inversions")

    if df.index.has_duplicates:
        raise ValueError("Unresolved duplicate timestamps")

    # Verify that every OHLCV observation is preserved.
    pd.testing.assert_frame_equal(
        pd.DataFrame(prices).reset_index(drop=True),
        df.reset_index(drop=True),
        check_exact=True,
    )

    return (
        df,
        int(repair_mask.sum()),
        list(index[ambiguous_mask]),
    )


def verify_against_ib(data, store):
    """Independently verify the reconstruction on SOFR."""

    code = "SOFR"
    month = "202612"
    day = "2022-02-28"

    dataBroker(data)

    contract = futuresContract(code, month)

    stored = store.get_prices_at_frequency_for_contract_object(
        contract,
        frequency=HOURLY_FREQ,
    )

    corrected, _, _ = reconstruct(stored)

    contract_data = data.broker_futures_contract

    enriched = contract_data.get_contract_object_with_IB_data(
        contract,
        allow_expired=True,
    )

    client = contract_data.ib_client

    ib_contract = client.ib_futures_contract(
        enriched,
        allow_expired=True,
    )

    bars = client.ib.reqHistoricalData(
        ib_contract,
        endDateTime=datetime(
            2022, 3, 2, tzinfo=timezone.utc
        ),
        durationStr="1 W",
        barSizeSetting="1 hour",
        whatToShow="TRADES",
        useRTH=True,
        formatDate=2,
        timeout=120,
    )

    raw = util.df(bars)

    if raw is None or raw.empty:
        raise RuntimeError("IB verification returned no data")

    raw.index = (
        pd.to_datetime(raw["date"], utc=True)
        .dt.tz_localize(None)
    )

    raw = raw[
        ["open", "high", "low", "close", "volume"]
    ].copy()

    raw.columns = PRICE_COLUMNS

    expected = raw.loc[day]
    actual = corrected.loc[day, PRICE_COLUMNS]

    print("\n=== RECONSTRUCTED HISTORY ===")
    print(actual.to_string())

    print("\n=== INDEPENDENT IB HISTORY ===")
    print(expected.to_string())

    pd.testing.assert_frame_equal(
        actual,
        expected,
        check_dtype=False,
        check_index_type=False,
        check_names=False,
        check_freq=False,
        check_exact=False,
        rtol=1e-10,
        atol=1e-9,
    )

    print("\nIB RECONSTRUCTION VERIFICATION: PASS")


reports = []
ambiguous_records = []

with dataBlob(log_name="MXM-Timestamp-Repair") as data:

    store = diagPrices(data).db_futures_contract_price_data
    updater = updatePrices(data)

    # No writes are permitted unless this test passes.
    verify_against_ib(data, store)

    contracts = store.get_contracts_with_price_data_for_frequency(
        HOURLY_FREQ
    )

    contracts = sorted(
        contracts,
        key=lambda c: (c.instrument_code, c.date_str),
    )

    plan = []

    print("\n=== REPAIR INVENTORY ===")

    for contract in contracts:
        code = contract.instrument_code
        date = contract.date_str

        original = store.get_prices_at_frequency_for_contract_object(
            contract,
            frequency=HOURLY_FREQ,
        )

        try:
            corrected, count, ambiguous = reconstruct(original)

        except ValueError as exc:
            reports.append({
                "instrument": code,
                "contract": date,
                "status": "unresolved",
                "error": str(exc),
            })
            print(f"UNRESOLVED {code}/{date}: {exc}")
            continue

        reports.append({
            "instrument": code,
            "contract": date,
            "status": "repairable" if count else "unchanged",
            "rows": len(original),
            "timestamps_to_repair": count,
            "ambiguous_timestamps": len(ambiguous),
        })

        for timestamp in ambiguous:
            ambiguous_records.append({
                "instrument": code,
                "contract": date,
                "timestamp": timestamp,
            })

        if count:
            print(
                f"REPAIRABLE {code}/{date}: "
                f"{count} timestamps, "
                f"{len(ambiguous)} ambiguous"
            )
            plan.append(contract)

    report = pd.DataFrame(reports)

    report.to_csv(
        output / "repair_inventory.csv",
        index=False,
    )

    pd.DataFrame(
        ambiguous_records,
        columns=["instrument", "contract", "timestamp"],
    ).to_csv(
        output / "ambiguous_timestamps.csv",
        index=False,
    )

    print("\n=== REPAIR PLAN ===")
    print("Hourly histories inspected:", len(contracts))
    print("Histories requiring repair:", len(plan))
    print(
        "Timestamps to repair:",
        report["timestamps_to_repair"].sum(),
    )
    print("Ambiguous timestamps:", len(ambiguous_records))
    print(
        "Unresolved histories:",
        (report["status"] == "unresolved").sum(),
    )

    if args.execute:

        backup = output / "backup"
        backup.mkdir()

        print("\n=== EXECUTING REPAIR ===")

        for i, contract in enumerate(plan, 1):

            code = contract.instrument_code
            date = contract.date_str
            label = f"{code}_{date}"

            original = store.get_prices_at_frequency_for_contract_object(
                contract,
                frequency=HOURLY_FREQ,
            )

            original_merged = (
                store.get_merged_prices_for_contract_object(
                    contract
                )
            )

            corrected, count, _ = reconstruct(original)

            # Preserve original data, including row ordering
            # and duplicate timestamps.
            pd.DataFrame(original).to_pickle(
                backup / f"{label}_hourly.pkl"
            )

            pd.DataFrame(original_merged).to_pickle(
                backup / f"{label}_merged.pkl"
            )

            updater.overwrite_prices_at_frequency_for_contract(
                contract_object=contract,
                new_prices=futuresContractPrices(corrected),
                frequency=HOURLY_FREQ,
            )

            # Verify persisted hourly data.
            persisted = (
                store.get_prices_at_frequency_for_contract_object(
                    contract,
                    frequency=HOURLY_FREQ,
                )
            )

            pd.testing.assert_frame_equal(
                pd.DataFrame(persisted),
                corrected,
                check_dtype=False,
                check_index_type=False,
                check_freq=False,
                check_exact=True,
            )

            # Reconstruct merged prices using native PST.
            write_merged_prices_for_contract(
                data=data,
                contract_object=contract,
                list_of_frequencies=[
                    HOURLY_FREQ,
                    DAILY_PRICE_FREQ,
                ],
            )

            merged = store.get_merged_prices_for_contract_object(
                contract
            )

            assert merged.index.is_monotonic_increasing
            assert not merged.index.has_duplicates

            print(
                f"REPAIRED [{i}/{len(plan)}] "
                f"{label}: {count} timestamps"
            )

        print("\nREPAIR COMPLETE")

    else:
        print("\nDRY RUN COMPLETE — NO PRICE WRITES")

print("Reports:", output)

