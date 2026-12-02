
from pathlib import Path
from datetime import datetime, timezone

import numpy as np
import pandas as pd
from ib_async import util

from syscore.dateutils import HOURLY_FREQ
from sysdata.data_blob import dataBlob
from sysobjects.contracts import futuresContract
from sysproduction.data.broker import dataBroker
from sysproduction.data.prices import diagPrices


root = Path.home() / "logs" / "mxm_timestamp_repair"

source = sorted(
    root.glob("*/ambiguous_timestamps.csv")
)[-1]

ambiguous = pd.read_csv(
    source,
    dtype={"contract": str},
    parse_dates=["timestamp"],
)

print("Source:", source)
print("Ambiguous observations:", len(ambiguous))

PRICE_COLUMNS = ["OPEN", "HIGH", "LOW", "FINAL", "VOLUME"]

results = []

with dataBlob(log_name="MXM-Ambiguous-Timestamps") as data:

    dataBroker(data)
    store = diagPrices(data).db_futures_contract_price_data
    contract_data = data.broker_futures_contract
    client = contract_data.ib_client

    for (code, date), group in ambiguous.groupby(
        ["instrument", "contract"]
    ):
        contract = futuresContract(code, date)

        stored = pd.DataFrame(
            store.get_prices_at_frequency_for_contract_object(
                contract,
                frequency=HOURLY_FREQ,
            )
        )

        enriched = contract_data.get_contract_object_with_IB_data(
            contract,
            allow_expired=True,
        )

        ib_contract = client.ib_futures_contract(
            enriched,
            allow_expired=True,
        )

        end = min(
            datetime.now(timezone.utc),
            (
                group["timestamp"].max().normalize()
                + pd.Timedelta(days=1)
            ).tz_localize("UTC").to_pydatetime(),
        )

        bars = client.ib.reqHistoricalData(
            ib_contract,
            endDateTime=end,
            durationStr="5 Y",
            barSizeSetting="1 hour",
            whatToShow="TRADES",
            useRTH=True,
            formatDate=2,
            timeout=120,
        )

        raw = util.df(bars)

        if raw is None or raw.empty:
            fresh = pd.DataFrame(
                columns=PRICE_COLUMNS,
                index=pd.DatetimeIndex([]),
            )
        else:
            fresh = raw[
                ["open", "high", "low", "close", "volume"]
            ].copy()

            fresh.columns = PRICE_COLUMNS
            fresh.index = (
                pd.to_datetime(raw["date"], utc=True)
                .dt.tz_localize(None)
            )

        for timestamp in group["timestamp"]:

            original = stored.loc[timestamp, PRICE_COLUMNS]
            midnight = timestamp.normalize()

            candidates = fresh.loc[
                fresh.index.isin([midnight, timestamp])
            ]

            matches = []

            for candidate_time, candidate in candidates.iterrows():

                if np.allclose(
                    original.to_numpy(dtype=float),
                    candidate.to_numpy(dtype=float),
                    rtol=1e-10,
                    atol=1e-9,
                ):
                    matches.append(candidate_time)

            if len(matches) == 1:
                resolved = matches[0]
                status = (
                    "preserve"
                    if resolved == timestamp
                    else "restore_midnight"
                )
            else:
                resolved = None
                status = "unresolved"

            results.append({
                "instrument": code,
                "contract": date,
                "conId": ib_contract.conId,
                "stored_timestamp": timestamp,
                "resolved_timestamp": resolved,
                "status": status,
                "matches": len(matches),
            })

        print(f"CHECKED {code}/{date}: {len(group)}")

report = pd.DataFrame(results)

destination = source.parent / "ambiguous_resolution.csv"
report.to_csv(destination, index=False)

print("\n=== RESOLUTION SUMMARY ===")
print(report["status"].value_counts())
print("\nReport:", destination)
print("COMPLETE — NO PRICE WRITES")

