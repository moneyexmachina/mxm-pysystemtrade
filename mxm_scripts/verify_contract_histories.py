
from datetime import timezone
from pathlib import Path

import numpy as np
import pandas as pd
from ib_async import util

from sysdata.data_blob import dataBlob
from sysproduction.data.broker import dataBroker
from sysproduction.data.prices import diagPrices
from sysobjects.contracts import futuresContract
from sysbrokers.IB.ib_instruments import ib_futures_instrument
from syscore.dateutils import DAILY_PRICE_FREQ, HOURLY_FREQ


# Explicit provider identities from the earlier identity audit.
# End dates deliberately avoid the current incomplete session.

SAMPLES = [
    ("DAX", "202412", 691978117, "2024-12-18"),
    ("CRUDE_W", "202501", 304037391, "2024-12-18"),
    ("SOFR", "202612", 385575900, "2026-11-25"),
    ("VIX", "202501", 698511274, "2025-01-15"),
    ("CRUDE_W", "202712", 342054429, "2026-11-25"),
    ("BUTTER", "202501", 611473817, "2025-01-15"),
    ("SOFR", "202409", 385575854, "2024-12-16"),
]

COLUMNS = ["OPEN", "HIGH", "LOW", "FINAL", "VOLUME"]

reports = []

with dataBlob(log_name="MXM-Contract-History-Verification") as data:

    dataBroker(data)

    store = diagPrices(data).db_futures_contract_price_data
    instrument_data = data.broker_futures_instrument
    client = data.broker_futures_contract.ib_client

    for code, month, conid, end_date in SAMPLES:

        print(f"\n=== {code}/{month} ===")

        instrument = (
            instrument_data
            .get_futures_instrument_object_with_IB_data(code)
        )

        pattern = ib_futures_instrument(instrument)
        pattern.lastTradeDateOrContractMonth = month

        details = client.get_contract_details(
            pattern,
            allow_expired=True,
            allow_multiple_contracts=True,
        )

        matches = [
            d for d in details
            if d.contract.conId == conid
            and d.contractMonth == month
        ]

        assert len(matches) == 1, (code, month, conid)

        ib_contract = matches[0].contract
        ib_contract.includeExpired = True

        print(
            "Identity:", ib_contract.conId,
            ib_contract.localSymbol,
            ib_contract.lastTradeDateOrContractMonth,
        )

        contract = futuresContract(code, month)

        end = pd.Timestamp(end_date, tz="UTC")
        start = end - pd.Timedelta(days=14)

        for frequency, bar_size in [
            (DAILY_PRICE_FREQ, "1 day"),
            (HOURLY_FREQ, "1 hour"),
        ]:

            stored = pd.DataFrame(
                store.get_prices_at_frequency_for_contract_object(
                    contract,
                    frequency=frequency,
                )
            )[COLUMNS].copy()

            bars = client.ib.reqHistoricalData(
                ib_contract,
                endDateTime=end.to_pydatetime(),
                durationStr="1 M",
                barSizeSetting=bar_size,
                whatToShow="TRADES",
                useRTH=True,
                formatDate=2,
                timeout=120,
            )

            raw = util.df(bars)

            if raw is None or raw.empty:
                print(f"{frequency}: NO IB DATA")
                reports.append({
                    "instrument": code,
                    "contract": month,
                    "frequency": str(frequency),
                    "status": "no_ib_data",
                })
                continue

            fresh = raw[
                ["open", "high", "low", "close", "volume"]
            ].copy()

            fresh.columns = COLUMNS

            fresh.index = pd.DatetimeIndex(
                pd.to_datetime(raw["date"], utc=True)
            ).tz_localize(None)

            if frequency == DAILY_PRICE_FREQ:
                # Compare trading dates, not PST's synthetic
                # daily closing timestamps.
                stored.index = stored.index.normalize()
                fresh.index = fresh.index.normalize()

            start_naive = start.tz_localize(None)
            end_naive = end.tz_localize(None)

            stored = stored.loc[
                (stored.index >= start_naive)
                & (stored.index < end_naive)
            ]

            fresh = fresh.loc[
                (fresh.index >= start_naive)
                & (fresh.index < end_naive)
            ]

            assert stored.index.is_unique
            assert fresh.index.is_unique

            common = stored.index.intersection(fresh.index)

            a = stored.loc[common]
            b = fresh.loc[common]

            equal = np.isclose(
                a.to_numpy(dtype=float),
                b.to_numpy(dtype=float),
                rtol=1e-10,
                atol=1e-9,
            )

            differences = (~equal).sum(axis=0)
            mismatch_rows = int((~equal).any(axis=1).sum())

            stored_only = len(
                stored.index.difference(fresh.index)
            )
            ib_only = len(
                fresh.index.difference(stored.index)
            )

            status = (
                "pass"
                if len(common) > 0
                and mismatch_rows == 0
                and stored_only == 0
                and ib_only == 0
                else "review"
            )

            result = {
                "instrument": code,
                "contract": month,
                "conId": conid,
                "frequency": str(frequency),
                "stored_rows": len(stored),
                "ib_rows": len(fresh),
                "matched_timestamps": len(common),
                "stored_only": stored_only,
                "ib_only": ib_only,
                "mismatch_rows": mismatch_rows,
                "positive_volume_matches": int(
                    (b["VOLUME"] > 0).sum()
                ),
                "status": status,
            }

            result.update({
                f"{column}_differences": int(count)
                for column, count in zip(COLUMNS, differences)
            })

            reports.append(result)

            print(
                f"{frequency}: {status.upper()} "
                f"common={len(common)} "
                f"stored_only={stored_only} "
                f"ib_only={ib_only} "
                f"mismatches={mismatch_rows}"
            )

            if mismatch_rows:
                affected = common[(~equal).any(axis=1)][:5]

                print("STORED:")
                print(stored.loc[affected].to_string())

                print("INDEPENDENT IB:")
                print(fresh.loc[affected].to_string())


report = pd.DataFrame(reports)

destination = Path.home() / "logs" / "mxm_contract_verification.csv"
report.to_csv(destination, index=False)

print("\n=== VERIFICATION SUMMARY ===")
print(report.to_string(index=False))
print("\n", report["status"].value_counts())

print("\nReport:", destination)
print("COMPLETE — NO PRICE WRITES")

