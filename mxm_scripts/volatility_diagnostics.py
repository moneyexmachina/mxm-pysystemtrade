"""Read-only volatility and estimator maturity diagnostics."""

from contextlib import ExitStack
from pathlib import Path

import numpy as np
import pandas as pd

from syscore.dateutils import BUSINESS_DAYS_IN_YEAR
from sysdata.data_blob import dataBlob
from sysdata.sim.csv_futures_sim_data import csvFuturesSimData
from sysproduction.data.sim_data import (
    get_sim_data_object_for_production,
)
from sysquant.estimators.vol import (
    simple_ewvol_calc,
    mixed_vol_calc,
    apply_min_vol,
    backfill_vol,
)
from systems.provided.mxm_v01.run_system import futures_system


ROOT = (
    Path.home()
    / "backtests/mxm_v01_operational"
    / "20261203_093453_587810"
)

OUT = ROOT / "analysis/volatility"
OUT.mkdir(parents=True, exist_ok=True)

STIRS = ["SOFR", "EURIBOR", "FED"]


def series(x):
    if isinstance(x, pd.DataFrame):
        assert x.shape[1] == 1
        x = x.iloc[:, 0]

    return x.sort_index().astype(float)


def calculate_components(returns, config):

    fast = simple_ewvol_calc(
        returns,
        days=config["days"],
        min_periods=config["min_periods"],
    )

    slow = fast.ewm(
        span=(
            config["slow_vol_years"]
            * BUSINESS_DAYS_IN_YEAR
        )
    ).mean()

    p = config["proportion_of_slow_vol"]

    mixed = apply_min_vol(
        (1-p)*fast + p*slow,
        vol_abs_min=config["vol_abs_min"],
    )

    if config["backfill"]:
        mixed = backfill_vol(mixed)

    return fast, slow, mixed


def export_source(source):

    destination = OUT / source
    destination.mkdir(exist_ok=True)

    matrices = {
        name: {}
        for name in [
            "returns",
            "fast_vol",
            "slow_vol",
            "mixed_vol",
            "annual_pct_vol",
            "daily_gbp_contract_vol",
            "normalised_returns",
            "slow_fast_ratio",
            "mixed_fast_ratio",
        ]
    }

    summaries = {}
    truncation = {}

    with ExitStack() as stack:

        if source == "operational":
            data = stack.enter_context(
                dataBlob(log_name="MXM-Vol-Diagnostics")
            )
            sim_data = get_sim_data_object_for_production(
                data
            )
        else:
            sim_data = csvFuturesSimData()

        system = futures_system(sim_data=sim_data)

        config = dict(
            system.config.volatility_calculation
        )

        print("\nSOURCE:", source)
        print("EFFECTIVE VOL CONFIG:", config)

        assert config["func"].endswith(
            ".mixed_vol_calc"
        )

        returns_method = getattr(
            system.rawdata,
            config["name_returns_attr_in_rawdata"],
        )

        multiplier = config[
            "multiplier_to_get_daily_vol"
        ]

        print("Native daily vol multiplier:", multiplier)
        print("Business days:", BUSINESS_DAYS_IN_YEAR)

        (destination / "vol_config.txt").write_text(
            repr(config)
        )

        instruments = system.get_instrument_list()

        errors = {}

        for number, code in enumerate(
            instruments, start=1
        ):

            print(
                f"{source} {number}/{len(instruments)} "
                f"{code}",
                flush=True,
            )

            try:
                returns = series(returns_method(code))

                fast, slow, mixed = calculate_components(
                    returns, config
                )

                fast *= multiplier
                slow *= multiplier
                mixed *= multiplier

                native = series(
                    system.rawdata
                    .daily_returns_volatility(code)
                )

                # Verify the decomposition against the
                # actual native estimator.
                reconstructed = mixed.reindex(native.index)

                np.testing.assert_allclose(
                    reconstructed.to_numpy(),
                    native.to_numpy(),
                    rtol=1e-10,
                    atol=1e-12,
                    equal_nan=True,
                )

                pct_vol = series(
                    system.rawdata
                    .get_daily_percentage_volatility(code)
                )

                gbp_vol = series(
                    system.positionSize
                    .get_instrument_value_vol(code)
                )

                # Use native daily price returns and the
                # previous day's volatility estimate.
                daily_returns = series(
                    system.rawdata.daily_returns(code)
                )

                normalised = (
                    daily_returns
                    / native.reindex(
                        daily_returns.index
                    ).shift(1)
                )

                # Exclude observations before the first
                # genuinely estimated fast volatility.
                first_valid = fast.first_valid_index()

                if first_valid is None:
                    raise ValueError(
                        "No valid fast volatility"
                    )

                normalised = normalised.loc[
                    normalised.index > first_valid
                ]

                # Ratios refer to native estimator units.
                slow_fast = slow / fast.replace(
                    0, np.nan
                )

                mixed_fast = native / fast.replace(
                    0, np.nan
                )

                outputs = {
                    "returns": returns,
                    "fast_vol": fast,
                    "slow_vol": slow,
                    "mixed_vol": native,
                    "annual_pct_vol":
                        pct_vol
                        * np.sqrt(BUSINESS_DAYS_IN_YEAR),
                    "daily_gbp_contract_vol": gbp_vol,
                    "normalised_returns": normalised,
                    "slow_fast_ratio": slow_fast,
                    "mixed_fast_ratio": mixed_fast,
                }

                for name, values in outputs.items():
                    matrices[name][code] = values

                summaries[code] = {
                    "return_observations":
                        returns.count(),
                    "first_return":
                        returns.first_valid_index(),
                    "first_fast_vol": first_valid,
                    "last_return":
                        returns.last_valid_index(),
                    "fast_vol":
                        fast.iloc[-1],
                    "slow_vol":
                        slow.iloc[-1],
                    "mixed_vol":
                        native.iloc[-1],
                    "slow_fast_ratio":
                        slow_fast.iloc[-1],
                    "mixed_fast_ratio":
                        mixed_fast.iloc[-1],
                    "annual_pct_vol":
                        outputs[
                            "annual_pct_vol"
                        ].iloc[-1],
                    "daily_gbp_contract_vol":
                        gbp_vol.iloc[-1],
                    "normalised_std_64":
                        normalised.tail(64).std(),
                    "normalised_std_128":
                        normalised.tail(128).std(),
                    "normalised_std_256":
                        normalised.tail(256).std(),
                    "normalised_count_256":
                        normalised.tail(256).count(),
                }

                # Controlled research experiment.
                # Reinitialise the estimator using only
                # the preceding 1, 2, 3 or 5 years of
                # the identical research input series.

                if source == "research":

                    kwargs = {
                        k: v
                        for k, v in config.items()
                        if k not in [
                            "func",
                            "name_returns_attr_in_rawdata",
                            "multiplier_to_get_daily_vol",
                        ]
                    }

                    for years in [1, 2, 3, 5]:

                        cutoff = (
                            returns.index[-1]
                            - pd.DateOffset(years=years)
                        )

                        truncated = returns.loc[cutoff:]

                        if (
                            returns.first_valid_index()
                            >= cutoff
                        ):
                            continue

                        short = mixed_vol_calc(
                            truncated, **kwargs
                        ) * multiplier

                        comparison = pd.DataFrame({
                            "full": native,
                            "truncated": short,
                        }).dropna()

                        if comparison.empty:
                            continue

                        ratio = (
                            comparison["truncated"]
                            / comparison["full"]
                        )

                        truncation[(code, years)] = {
                            "full_observations":
                                returns.count(),
                            "truncated_observations":
                                truncated.count(),
                            "terminal_full_vol":
                                native.iloc[-1],
                            "terminal_truncated_vol":
                                short.iloc[-1],
                            "terminal_ratio":
                                ratio.iloc[-1],
                            "median_ratio_last_64":
                                ratio.tail(64).median(),
                        }

            except Exception as exc:
                errors[code] = repr(exc)
                print("ERROR:", code, repr(exc))

    for name, values in matrices.items():
        pd.DataFrame(values).to_csv(
            destination / f"{name}.csv"
        )

    summary = pd.DataFrame.from_dict(
        summaries, orient="index"
    )

    summary.to_csv(destination / "summary.csv")

    if truncation:
        t = pd.DataFrame.from_dict(
            truncation, orient="index"
        )
        t.index = pd.MultiIndex.from_tuples(
            t.index, names=["instrument", "years"]
        )
        t.to_csv(destination / "truncation.csv")

    print("\nSUCCESSFUL INSTRUMENTS:", len(summary))
    print("ERRORS:", errors)

    columns = [
        "return_observations",
        "slow_fast_ratio",
        "mixed_fast_ratio",
        "annual_pct_vol",
        "daily_gbp_contract_vol",
        "normalised_std_256",
    ]

    if not summary.empty:
        print("\nCROSS-SECTIONAL SUMMARY")
        print(
            summary[columns]
            .describe()
            .round(3)
            .to_string()
        )

        print("\nSTIR DIAGNOSTICS")
        print(
            summary.reindex(STIRS)[columns]
            .round(3)
            .to_string()
        )

    if errors:
        pd.Series(errors).to_csv(
            destination / "errors.csv"
        )
        raise RuntimeError(
            f"{len(errors)} instruments failed"
        )


if __name__ == "__main__":
    export_source("operational")
    export_source("research")
