
import csv
import logging
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from sysdata.data_blob import dataBlob
from sysproduction.data.broker import dataBroker
from sysproduction.data.prices import diagPrices
from syscore.dateutils import DAILY_PRICE_FREQ, HOURLY_FREQ


OUTPUT = Path.home() / "logs" / "mxm_raw_data_audit"
OUTPUT.mkdir(parents=True, exist_ok=True)

MONTH_CODES = "FGHJKMNQUVXZ"
CURRENT_MONTH = pd.Timestamp.now().strftime("%Y%m")
PRICE_COLUMNS = ["OPEN", "HIGH", "LOW", "FINAL"]

with open("systems/provided/mxm_v01/config.yaml") as f:
    universe = set(yaml.safe_load(f)["instrument_weights"])

with open("data/futures/csvconfig/rollconfig.csv") as f:
    roll_config = {
        row["Instrument"]: row
        for row in csv.DictReader(f)
    }


def contract_key(contract):
    return contract.instrument_code, contract.date_str


def inspect_prices(prices):
    df = pd.DataFrame(prices)
    result = {"rows": len(df)}

    if df.empty:
        return result

    index = df.index
    final = df["FINAL"]
    ohlc = df[PRICE_COLUMNS]

    duplicates = index.duplicated(keep=False)

    result.update(
        first_timestamp=str(index.min()),
        last_timestamp=str(index.max()),
        duplicate_timestamps=int(
            index.duplicated().sum()
        ),
        conflicting_duplicate_timestamps=int(
            df.loc[duplicates]
            .groupby(level=0)
            .nunique(dropna=False)
            .gt(1)
            .any(axis=1)
            .sum()
        ),
        monotonic=bool(index.is_monotonic_increasing),
        invalid_timestamps=int(index.isna().sum()),
        nan_final=int(final.isna().sum()),
        infinite_final=int(np.isinf(final).sum()),
        zero_final=int((final == 0).sum()),
        negative_final=int((final < 0).sum()),
        missing_ohlc=int(
            ohlc.isna().any(axis=1).sum()
        ),
        inverted_high_low=int(
            (df["HIGH"] < df["LOW"]).sum()
        ),
        open_outside_range=int(
            (
                (df["OPEN"] > df["HIGH"])
                | (df["OPEN"] < df["LOW"])
            ).sum()
        ),
        final_outside_range=int(
            (
                (final > df["HIGH"])
                | (final < df["LOW"])
            ).sum()
        ),
        zero_volume=int((df["VOLUME"] == 0).sum()),
        negative_volume=int((df["VOLUME"] < 0).sum()),
        positive_volume=int((df["VOLUME"] > 0).sum()),
        min_final=final.min(),
        max_final=final.max(),
        distinct_final=final.nunique(),
    )

    return result


logging.getLogger("pymongo").setLevel(logging.WARNING)

discovered = set()
discovery_errors = []
rows = []

with dataBlob(log_name="MXM-Raw-Data-Audit") as data:
    broker = dataBroker(data)
    store = diagPrices(data).db_futures_contract_price_data

    instrument_data = data.broker_futures_instrument
    client = data.broker_futures_contract.ib_client

    # 1. Authoritative current IB contract enumeration.

    for code in sorted(universe):
        try:
            instrument = (
                instrument_data
                .get_futures_instrument_object_with_IB_data(code)
            )

            months = client.broker_get_futures_contract_month_list(
                instrument,
                allow_expired=True,
            )

            discovered.update(
                (code, month + "00") for month in months
            )

            print(f"DISCOVERY {code}: {len(months)}")

        except Exception as exc:
            discovery_errors.append(
                {"instrument": code, "error": repr(exc)}
            )
            print(f"DISCOVERY ERROR {code}: {exc!r}")

    # 2. Enumerate everything actually persisted.

    inventories = {
        "daily": {
            contract_key(c): c
            for c in store.get_contracts_with_price_data_for_frequency(
                DAILY_PRICE_FREQ
            )
        },
        "hourly": {
            contract_key(c): c
            for c in store.get_contracts_with_price_data_for_frequency(
                HOURLY_FREQ
            )
        },
        "merged": {
            contract_key(c): c
            for c in store.get_contracts_with_merged_price_data()
        },
    }

    stored_keys = set().union(
        *(set(inventory) for inventory in inventories.values())
    )

    all_keys = sorted(discovered | stored_keys)

    # 3. Inspect every persisted history.

    for i, key in enumerate(all_keys, 1):
        code, contract_id = key
        month = contract_id[:6]
        month_code = MONTH_CODES[int(month[4:6]) - 1]

        roll = roll_config.get(code, {})

        for frequency, inventory in inventories.items():
            row = {
                "instrument": code,
                "contract_id": contract_id,
                "contract_month": month,
                "frequency": frequency,
                "in_universe": code in universe,
                "discovered": key in discovered,
                "listed_in_store": key in inventory,
                "past_nominal_month": month < CURRENT_MONTH,
                "priced_cycle": month_code in roll.get(
                    "PricedRollCycle", ""
                ),
                "held_cycle": month_code in roll.get(
                    "HoldRollCycle", ""
                ),
                "rows": 0,
                "status": "missing",
            }

            if key in inventory:
                contract = inventory[key]

                try:
                    if frequency == "merged":
                        prices = (
                            store.get_merged_prices_for_contract_object(
                                contract
                            )
                        )
                    else:
                        freq = (
                            DAILY_PRICE_FREQ
                            if frequency == "daily"
                            else HOURLY_FREQ
                        )

                        prices = (
                            store.get_prices_at_frequency_for_contract_object(
                                contract,
                                frequency=freq,
                            )
                        )

                    row.update(inspect_prices(prices))
                    row["status"] = (
                        "populated" if len(prices) else "empty"
                    )

                except Exception as exc:
                    row["status"] = "error"
                    row["error"] = repr(exc)

            rows.append(row)

        if i % 100 == 0:
            print(f"AUDIT {i}/{len(all_keys)}")


# 4. Produce the audit reports.

audit = pd.DataFrame(rows)

audit.to_csv(
    OUTPUT / "contract_audit.csv", index=False
)

pd.DataFrame(
    discovery_errors,
    columns=["instrument", "error"],
).to_csv(
    OUTPUT / "discovery_errors.csv", index=False
)

expected = audit[
    audit["in_universe"] & audit["discovered"]
].copy()

missing = expected[
    expected["status"].isin(["missing", "empty"])
]

missing.to_csv(
    OUTPUT / "missing_histories.csv", index=False
)

historical_missing = missing[
    missing["past_nominal_month"]
    & missing["priced_cycle"]
]

historical_missing.to_csv(
    OUTPUT / "historical_priced_cycle_gaps.csv",
    index=False,
)

coverage = (
    expected
    .groupby(["instrument", "frequency", "status"])
    .size()
    .unstack(fill_value=0)
)

coverage.to_csv(
    OUTPUT / "instrument_coverage.csv"
)

outside_discovery = audit[
    audit["listed_in_store"] & ~audit["discovered"]
]

outside_discovery.to_csv(
    OUTPUT / "outside_discovery.csv", index=False
)

issues = audit[
    (audit["status"] == "error")
    | (audit["duplicate_timestamps"].fillna(0) > 0)
    | (audit["monotonic"] == False)
    | (audit["invalid_timestamps"].fillna(0) > 0)
    | (audit["nan_final"].fillna(0) > 0)
    | (audit["infinite_final"].fillna(0) > 0)
    | (audit["zero_final"].fillna(0) > 0)
    | (audit["negative_final"].fillna(0) > 0)
    | (audit["missing_ohlc"].fillna(0) > 0)
    | (audit["inverted_high_low"].fillna(0) > 0)
    | (audit["open_outside_range"].fillna(0) > 0)
    | (audit["final_outside_range"].fillna(0) > 0)
]

issues.to_csv(
    OUTPUT / "integrity_issues.csv", index=False
)

audit[
    audit["instrument"].isin(
        ["COTTON", "COTTON2", "SOFR", "VNKI"]
    )
].to_csv(
    OUTPUT / "targeted_instruments.csv", index=False
)


# 5. Console summary.

print("\n=== UNIVERSE ===")
print("Configured instruments:", len(universe))
print("Discovered contracts:", len(discovered))
print("Discovery errors:", len(discovery_errors))

print("\n=== COVERAGE ===")
print(pd.crosstab(
    expected["frequency"], expected["status"]
))

print("\n=== ROW COUNTS ===")
print(audit.groupby("frequency")["rows"].sum())

print("\n=== HISTORICAL PRICED-CYCLE GAPS ===")
print(pd.crosstab(
    historical_missing["instrument"],
    historical_missing["frequency"],
))

print("\n=== INTEGRITY ===")

integrity_columns = [
    "duplicate_timestamps",
    "conflicting_duplicate_timestamps",
    "invalid_timestamps",
    "nan_final",
    "infinite_final",
    "zero_final",
    "negative_final",
    "missing_ohlc",
    "inverted_high_low",
    "open_outside_range",
    "final_outside_range",
]

print(
    audit.groupby("frequency")[integrity_columns]
    .sum()
    .T
    .to_string()
)

print("\nNon-monotonic histories:")
print(
    audit[audit["monotonic"] == False]
    .groupby("frequency")
    .size()
)

print("\n=== COTTON2 COVERAGE ===")
print(coverage.loc[
    coverage.index.get_level_values("instrument")
    == "COTTON2"
])

print("\nReports written to:", OUTPUT)
print("AUDIT COMPLETE")

