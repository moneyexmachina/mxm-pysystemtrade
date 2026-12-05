import argparse
import traceback
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from sysdata.data_blob import dataBlob
from sysdata.csv.csv_roll_calendars import csvRollCalendarData
from sysdata.csv.csv_roll_parameters import csvRollParametersData
from sysobjects.roll_calendars import rollCalendar
from sysproduction.data.prices import diagPrices

from sysinit.futures.build_roll_calendars import (
    generate_approximate_calendar,
    adjust_to_price_series,
)
from sysinit.futures.multipleprices_from_db_prices_and_csv_calendars_to_db import (
    process_multiple_prices_single_instrument,
)
from sysinit.futures.adjustedprices_from_db_multiple_to_db import (
    process_adjusted_prices_single_instrument,
)


parser = argparse.ArgumentParser()
parser.add_argument("--execute", action="store_true")
parser.add_argument("--verify-existing", action="store_true")
args = parser.parse_args()

if args.execute and args.verify_existing:
    parser.error("--execute and --verify-existing are mutually exclusive")

calendar_path = (
    Path.home() / "data/mxm_initialisation/roll_calendars"
)

report_path = (
    Path.home() / "logs/mxm_derived_commissioning"
)

calendar_path.mkdir(parents=True, exist_ok=True)
report_path.mkdir(parents=True, exist_ok=True)

with open("systems/provided/mxm_v01/config.yaml") as f:
    universe = sorted(yaml.safe_load(f)["instrument_weights"])

assert len(universe) == 157

parameters_data = csvRollParametersData()
calendar_store = csvRollCalendarData(str(calendar_path))

results = []

with dataBlob(log_name="MXM-Derived-Initialisation") as data:

    prices = diagPrices(data)

    raw_store = prices.db_futures_contract_price_data
    multiple_store = prices.db_futures_multiple_prices_data
    adjusted_store = prices.db_futures_adjusted_prices_data

    for i, code in enumerate(universe, 1):

        print(f"\n{'=' * 70}")
        print(f"[{i}/{len(universe)}] {code}")
        print("=" * 70)

        result = {"instrument": code}

        try:
            # Never overwrite existing production histories.

            exists = [
                code in calendar_store.get_list_of_instruments(),
                code in multiple_store.get_list_of_instruments(),
                code in adjusted_store.get_list_of_instruments(),
            ]

            if args.verify_existing:
                assert all(exists), "Missing persisted histories"

            if any(exists) and (
                not args.verify_existing or code == "DAX"
            ):
                assert all(exists), (
                    "Partial initialisation detected: "
                    f"calendar/multiple/adjusted = {exists}"
                )

                result["status"] = "ALREADY_INITIALISED"
                print("Already initialised — skipping")

            else:
                parameters = (
                    parameters_data.get_roll_parameters(code)
                )

                finals = (
                    raw_store
                    .get_merged_prices_for_instrument(code)
                    .final_prices()
                )

                cutoff = min(
                    max(
                        s.index.max()
                        for s in finals.values()
                        if not s.empty
                    ).normalize(),
                    pd.Timestamp.now().normalize(),
                )

                # Native approximate roll calendar.

                approximate = generate_approximate_calendar(
                    parameters, finals
                )

                pending = approximate[
                    approximate.index.normalize() > cutoff
                ]

                historical = approximate[
                    approximate.index.normalize() <= cutoff
                ]

                assert not pending.empty, "No pending roll"
                assert not historical.empty, "No historical rolls"

                expected = str(
                    pending.iloc[0].current_contract
                )

                calendar = rollCalendar(
                    adjust_to_price_series(
                        pd.concat([
                            historical,
                            pending.iloc[:1],
                        ]),
                        finals,
                    )
                )

                # VNKI: remove redundant starting boundary.

                if code == "VNKI":
                    assert calendar.index[0] == calendar.index[1]

                    assert str(
                        calendar.iloc[0].current_contract
                    ) == "20250100"

                    assert str(
                        calendar.iloc[1].current_contract
                    ) == "20250200"

                    calendar = rollCalendar(
                        calendar.iloc[1:].copy()
                    )

                assert not calendar.empty
                assert calendar.index.is_unique
                assert calendar.index.is_monotonic_increasing
                assert str(
                    calendar.iloc[-1].next_contract
                ) == expected

                assert (
                    calendar.index.normalize() <= cutoff
                ).all()

                # Native derived-price construction.

                multiple = (
                    process_multiple_prices_single_instrument(
                        code,
                        roll_calendar=calendar,
                        roll_parameters=parameters,
                        adjust_calendar_to_prices=False,
                        ADD_TO_DB=False,
                        ADD_TO_CSV=False,
                    )
                )

                adjusted = (
                    process_adjusted_prices_single_instrument(
                        code,
                        multiple_prices=multiple,
                        ADD_TO_DB=False,
                        ADD_TO_CSV=False,
                    )
                )

                # Remove unusable leading observations.

                first_valid = adjusted.first_valid_index()

                assert first_valid is not None

                trimmed = int(
                    (adjusted.index < first_valid).sum()
                )

                multiple = multiple.loc[first_valid:].copy()
                adjusted = adjusted.loc[first_valid:].copy()

                # Validate construction.

                assert not multiple.empty
                assert not adjusted.empty
                assert multiple.index.is_unique
                assert multiple.index.is_monotonic_increasing
                assert adjusted.index.equals(multiple.index)
                assert np.isfinite(adjusted).all()

                last = multiple.iloc[-1]

                assert str(last.PRICE_CONTRACT) == expected

                current_prices = multiple.loc[
                    multiple.PRICE_CONTRACT == expected,
                    "PRICE",
                ].dropna()

                assert not current_prices.empty

                assert (
                    adjusted.iloc[-1] == current_prices.iloc[-1]
                )

                complete = multiple[
                    ["PRICE", "FORWARD", "CARRY"]
                ].dropna()

                assert not complete.empty

                result.update({
                    "calendar_rows": len(calendar),
                    "trimmed": trimmed,
                    "rows": len(adjusted),
                    "dates": adjusted.index.normalize().nunique(),
                    "complete_dates": (
                        complete.index.normalize().nunique()
                    ),
                    "start": adjusted.index.min(),
                    "end": adjusted.index.max(),
                    "current": str(last.PRICE_CONTRACT),
                    "forward": str(last.FORWARD_CONTRACT),
                    "carry": str(last.CARRY_CONTRACT),
                    "last_valid_price": current_prices.index.max(),
                    "latest_price": current_prices.iloc[-1],
                })

                if args.execute:

                    # Persist through native PST interfaces.

                    calendar_store.add_roll_calendar(
                        code,
                        calendar,
                        ignore_duplication=False,
                    )

                    multiple_store.add_multiple_prices(
                        code,
                        multiple,
                        ignore_duplication=False,
                    )

                    adjusted_store.add_adjusted_prices(
                        code,
                        adjusted,
                        ignore_duplication=False,
                    )

                if args.execute or args.verify_existing:

                    # Verify calendar read-back.

                    saved_calendar = pd.DataFrame(
                        calendar_store.get_roll_calendar(code)
                    ).copy()

                    expected_calendar = pd.DataFrame(
                        calendar
                    ).copy()

                    saved_calendar.index = (
                        saved_calendar.index.as_unit("ns")
                    )

                    expected_calendar.index = (
                        expected_calendar.index.as_unit("ns")
                    )

                    for column in [
                        "current_contract",
                        "next_contract",
                        "carry_contract",
                    ]:
                        saved_calendar[column] = (
                            saved_calendar[column].astype(str)
                        )
                        expected_calendar[column] = (
                            expected_calendar[column].astype(str)
                        )

                    pd.testing.assert_frame_equal(
                        saved_calendar,
                        expected_calendar,
                        check_names=False,
                        check_exact=True,
                    )

                    # Verify multiple-price read-back.

                    saved_multiple = pd.DataFrame(
                        multiple_store.get_multiple_prices(code)
                    ).copy()

                    expected_multiple = pd.DataFrame(
                        multiple
                    ).copy()

                    saved_multiple.index = (
                        saved_multiple.index.as_unit("ns")
                    )

                    expected_multiple.index = (
                        expected_multiple.index.as_unit("ns")
                    )

                    pd.testing.assert_frame_equal(
                        saved_multiple,
                        expected_multiple,
                        check_exact=True,
                    )

                    # Verify adjusted-price read-back.

                    saved_adjusted = (
                        adjusted_store.get_adjusted_prices(code)
                    )

                    assert saved_adjusted.index.as_unit(
                        "ns"
                    ).equals(adjusted.index.as_unit("ns"))

                    np.testing.assert_array_equal(
                        saved_adjusted.to_numpy(),
                        adjusted.to_numpy(),
                    )

                    result["status"] = (
                        "VERIFIED_EXISTING"
                        if args.verify_existing
                        else "STORED_AND_VERIFIED"
                    )

                else:
                    result["status"] = "PASS"

                print("\nSUCCESS:", result)

        except Exception as exc:
            result["status"] = "REVIEW"
            result["error"] = repr(exc)
            traceback.print_exc()

        results.append(result)

        pd.DataFrame(results).to_csv(
            report_path / (
                "verification.csv"
                if args.verify_existing
                else "initialisation.csv"
            ),
            index=False,
        )

    print("\n=== PERSISTED UNIVERSE COVERAGE ===")

    multiple_codes = set(
        multiple_store.get_list_of_instruments()
    )

    adjusted_codes = set(
        adjusted_store.get_list_of_instruments()
    )

    calendar_codes = set(
        calendar_store.get_list_of_instruments()
    )

    target = set(universe)

    print("Target instruments:", len(target))
    print("Multiple prices:", len(target & multiple_codes))
    print("Adjusted prices:", len(target & adjusted_codes))
    print("Initial calendars:", len(target & calendar_codes))

    missing = target - (
        multiple_codes & adjusted_codes & calendar_codes
    )

    print("Missing:", sorted(missing))

report = pd.DataFrame(results)

print("\n=== INITIALISATION SUMMARY ===")
print(report["status"].value_counts().to_string())

review = report[report["status"] == "REVIEW"]

if not review.empty:
    print("\n=== EXCEPTIONS ===")
    print(review[["instrument", "error"]].to_string(index=False))

print("\nCOMPLETE")

if not review.empty or (args.execute and missing):
    raise SystemExit(1)
