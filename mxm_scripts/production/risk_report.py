"""MXM v0.1 standalone production risk report.

Read-only economic risk assessment using PySystemTrade production
holdings and the restored strategy risk estimation methodology.

The native correlation matrix is retained unchanged. An optional
PSD-repaired analytical comparison is explicitly identified as such.

This module does not modify strategy state, risk estimators,
production configuration, positions or orders.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import sys
import time
import warnings

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pandas as pd

# Native imports can emit logging configuration messages.
with contextlib.redirect_stdout(sys.stderr):
    from syscore.dateutils import ROOT_BDAYS_INYEAR
    from sysdata.data_blob import dataBlob
    from sysobjects.production.tradeable_object import instrumentStrategy
    from sysproduction.data.backtest import dataBacktest
    from sysproduction.data.optimal_positions import dataOptimalPositions
    from sysproduction.data.positions import diagPositions
    from sysproduction.data.instruments import diagInstruments


SCHEMA_VERSION = "0.2.0"

DEFAULT_STRATEGY = "mxm_v01"
DEFAULT_ECONOMIC_VOL_TARGET = 25.0

POSITION_TOLERANCE = 1e-8
MATRIX_TOLERANCE = 1e-8

PORTFOLIOS = (
    "ideal",
    "adjusted",
    "optimised",
    "actual",
)

TRACKING_ERROR_PAIRS = {
    "risk_overlay": ("ideal", "adjusted"),
    "optimisation": ("adjusted", "optimised"),
    "execution": ("optimised", "actual"),
    "total_implementation": ("ideal", "actual"),
}

GAUSSIAN_Z95 = 1.6448536269514722
GAUSSIAN_Z99 = 2.3263478740408408


@dataclass
class PortfolioSnapshot:
    strategy: str
    decision_id: str
    risk_date: Any
    capital: float
    base_currency: str
    nominal_vol_target: float
    positions: pd.DataFrame
    coverage: dict
    reconciliation: dict


@dataclass
class RiskSnapshot:
    correlation: pd.DataFrame
    stdev: pd.Series
    contract_values: pd.Series
    correlation_estimate: Any
    provenance: dict
    diagnostics: dict


def timestamp_range(series: pd.Series) -> dict:
    values = series.dropna()

    if values.empty:
        return {"first": None, "last": None}

    return {
        "first": str(values.min()),
        "last": str(values.max()),
    }


def extract_portfolio_snapshot(
    data,
    backtest,
    strategy: str,
) -> PortfolioSnapshot:

    system = backtest.system
    portfolio = system.portfolio

    capital = float(system.config.notional_trading_capital)

    if not math.isfinite(capital) or capital <= 0:
        raise ValueError(f"Invalid decision capital: {capital}")

    expected = set(system.get_instrument_list())

    optimal = dataOptimalPositions(data)
    actual = diagPositions(data)
    instrument_data = diagInstruments(data)

    raw_universe = set(
        optimal.get_list_of_instruments_for_strategy_with_optimal_position(
            strategy,
            raw_positions=True,
        )
    )

    optimised_universe = set(
        optimal.get_list_of_instruments_for_strategy_with_optimal_position(
            strategy,
            raw_positions=False,
        )
    )

    actual_universe = set(
        actual.get_list_of_instruments_for_strategy_with_position(
            strategy
        )
    )

    coverage = {
        "strategy_instruments": len(expected),
        "raw_target_records": len(raw_universe),
        "optimised_target_records": len(optimised_universe),
        "actual_position_records": len(actual_universe),
        "missing_raw": sorted(expected - raw_universe),
        "missing_optimised": sorted(expected - optimised_universe),
        "extra_raw": sorted(raw_universe - expected),
        "extra_optimised": sorted(optimised_universe - expected),
        "extra_actual": sorted(actual_universe - expected),
    }

    coverage_errors = (
        "missing_raw",
        "missing_optimised",
        "extra_raw",
        "extra_optimised",
        "extra_actual",
    )

    if any(coverage[name] for name in coverage_errors):
        raise ValueError(
            f"Portfolio universe mismatch: {coverage}"
        )

    rows = []

    for code in sorted(expected):

        key = instrumentStrategy(
            strategy_name=strategy,
            instrument_code=code,
        )

        raw = (
            optimal.get_current_optimal_position_for_instrument_strategy(
                key,
                raw_positions=True,
            )
        )

        opt = (
            optimal.get_current_optimal_position_for_instrument_strategy(
                key,
                raw_positions=False,
            )
        )

        ideal_series = (
            portfolio.get_notional_position_before_risk_scaling(
                code
            )
        )

        adjusted_series = portfolio.get_notional_position(code)

        rows.append({
            "instrument": code,
            "asset_class": instrument_data.get_asset_class(code),
            "ideal": float(ideal_series.iloc[-1]),
            "adjusted_state": float(adjusted_series.iloc[-1]),
            "adjusted": float(raw.optimal_position),
            "optimised": float(opt.optimised_position),
            "actual": float(
                actual.get_current_position_for_instrument_strategy(
                    key
                )
            ),
            "optimiser_input": float(opt.optimal_position),
            "observation": ideal_series.index[-1],
            "raw_timestamp": raw.date,
            "optimised_timestamp": opt.date,
        })

    positions = pd.DataFrame(rows).set_index("instrument")

    invalid_asset_classes = [
        code
        for code, asset_class in positions.asset_class.items()
        if not isinstance(asset_class, str)
        or not asset_class.strip()
    ]

    if invalid_asset_classes:
        raise ValueError(
            f"Missing asset-class classification: "
            f"{invalid_asset_classes}"
        )

    coverage["asset_class_count"] = int(
        positions.asset_class.nunique()
    )
    coverage["asset_classes"] = sorted(
        positions.asset_class.unique().tolist()
    )

    numeric_columns = [
        *PORTFOLIOS,
        "adjusted_state",
        "optimiser_input",
    ]

    if not np.isfinite(
        positions[numeric_columns].to_numpy(dtype=float)
    ).all():
        raise ValueError("Non-finite portfolio holdings")

    fractional_difference = (
        positions.adjusted - positions.adjusted_state
    )

    optimiser_input_difference = (
        positions.adjusted - positions.optimiser_input
    )

    max_fractional_difference = float(
        fractional_difference.abs().max()
    )

    max_optimiser_input_difference = float(
        optimiser_input_difference.abs().max()
    )

    reconciliation = {
        "fractional_target_max_abs_difference":
            max_fractional_difference,
        "fractional_target_match":
            max_fractional_difference <= POSITION_TOLERANCE,
        "optimiser_input_max_abs_difference":
            max_optimiser_input_difference,
        "optimiser_input_match":
            max_optimiser_input_difference <= POSITION_TOLERANCE,
        "position_observations":
            timestamp_range(positions.observation),
        "raw_target_timestamps":
            timestamp_range(positions.raw_timestamp),
        "optimised_target_timestamps":
            timestamp_range(positions.optimised_timestamp),
        "execution_deviation_instruments":
            int(
                positions.optimised.ne(positions.actual).sum()
            ),
    }

    if not reconciliation["fractional_target_match"]:
        raise ValueError(
            f"Fractional target reconciliation failed: "
            f"{reconciliation}"
        )

    if not reconciliation["optimiser_input_match"]:
        raise ValueError(
            f"Optimiser input reconciliation failed: "
            f"{reconciliation}"
        )

    risk_date = portfolio.common_index()[-1]

    if not positions.observation.eq(risk_date).all():
        raise ValueError(
            "Portfolio observations do not share the risk date"
        )

    return PortfolioSnapshot(
        strategy=strategy,
        decision_id=str(backtest.timestamp),
        risk_date=risk_date,
        capital=capital,
        base_currency=str(system.config.base_currency),
        nominal_vol_target=float(
            system.config.percentage_vol_target
        ),
        positions=positions,
        coverage=coverage,
        reconciliation=reconciliation,
    )


def matrix_diagnostics(matrix: pd.DataFrame) -> dict:

    values = matrix.to_numpy(dtype=float)

    finite = bool(np.isfinite(values).all())

    if not finite:
        raise ValueError("Non-finite correlation matrix")

    symmetric = bool(
        np.allclose(
            values,
            values.T,
            atol=MATRIX_TOLERANCE,
            rtol=0,
        )
    )

    unit_diagonal = bool(
        np.allclose(
            np.diag(values),
            1.0,
            atol=MATRIX_TOLERANCE,
            rtol=0,
        )
    )

    if not symmetric:
        raise ValueError("Non-symmetric correlation matrix")

    if not unit_diagonal:
        raise ValueError("Invalid correlation diagonal")

    eigenvalues = np.linalg.eigvalsh(values)

    minimum = float(eigenvalues.min())

    return {
        "dimension": len(matrix),
        "finite": finite,
        "symmetric": symmetric,
        "unit_diagonal": unit_diagonal,
        "minimum_eigenvalue": minimum,
        "maximum_eigenvalue": float(eigenvalues.max()),
        "negative_eigenvalues": int(
            (eigenvalues < -MATRIX_TOLERANCE).sum()
        ),
        "psd_within_tolerance":
            minimum >= -MATRIX_TOLERANCE,
        "psd_tolerance": MATRIX_TOLERANCE,
    }


def extract_risk_snapshot(
    backtest,
    snapshot: PortfolioSnapshot,
) -> RiskSnapshot:

    system = backtest.system
    portfolio = system.portfolio

    date = snapshot.risk_date
    instruments = snapshot.positions.index.tolist()

    started = time.monotonic()

    # Retrieve the correlation history directly, rather than
    # use get_correlation_matrix(), which can silently substitute
    # an identity correlation matrix on failure.
    history = (
        portfolio.get_list_of_instrument_returns_correlations()
    )

    estimate = history.most_recent_correlation_before_date(
        date
    )

    if estimate.is_boring:
        raise ValueError("Fallback correlation matrix returned")

    correlation = estimate.as_pd().reindex(
        index=instruments,
        columns=instruments,
    )

    stdev = pd.Series(
        dict(
            portfolio.get_stdev_estimate(
                relevant_date=date
            )
        ),
        dtype=float,
    ).reindex(instruments)

    contract_values = pd.Series(
        dict(
            portfolio.get_per_contract_value(
                relevant_date=date
            )
        ),
        dtype=float,
    ).reindex(instruments)

    for name, values in (
        ("Instrument volatility", stdev),
        ("Contract valuation", contract_values),
    ):
        if not np.isfinite(values.to_numpy()).all():
            raise ValueError(
                f"Invalid {name}: "
                f"{values[~np.isfinite(values)].index.tolist()}"
            )

    diagnostics = matrix_diagnostics(correlation)

    cached_ideal_vol = float(
        portfolio.get_portfolio_risk_for_original_positions()
        .iloc[-1]
    )

    provenance = {
        "model": "pysystemtrade_strategy_internal",
        "correlation_source":
            "portfolio.get_list_of_instrument_returns_correlations",
        "volatility_source":
            "portfolio.get_stdev_estimate",
        "valuation_source":
            "portfolio.get_per_contract_value",
        "correlation_history_reconstructed": True,
        "correlation_history_length": len(history.corr_list),
        "correlation_configuration":
            dict(system.config.instrument_returns_correlation),
        "volatility_configuration":
            dict(system.config.volatility_calculation),
        "annualisation_business_days":
            float(ROOT_BDAYS_INYEAR ** 2),
        "risk_date": str(date),
        "cached_ideal_vol_pct": cached_ideal_vol * 100,
        "fallback_matrix": False,
        "construction_seconds":
            time.monotonic() - started,
    }

    return RiskSnapshot(
        correlation=correlation,
        stdev=stdev,
        contract_values=contract_values,
        correlation_estimate=estimate,
        provenance=provenance,
        diagnostics=diagnostics,
    )


def portfolio_counts(
    snapshot: PortfolioSnapshot,
) -> dict:

    result = {}

    for name in PORTFOLIOS:
        positions = snapshot.positions[name]

        result[name] = {
            "nonzero": int(positions.ne(0).sum()),
            "long": int(positions.gt(0).sum()),
            "short": int(positions.lt(0).sum()),
            "missing": int(positions.isna().sum()),
        }

    return result


def calculate_exposures(
    snapshot: PortfolioSnapshot,
    risk: RiskSnapshot,
) -> pd.DataFrame:

    unit_risk = risk.stdev * risk.contract_values

    positions = snapshot.positions[list(PORTFOLIOS)]

    if not positions.index.equals(unit_risk.index):
        raise ValueError("Risk exposure alignment failure")

    return positions.mul(unit_risk, axis=0)


def evaluate_variance(
    exposure: pd.Series,
    correlation: pd.DataFrame,
) -> float:

    if not exposure.index.equals(correlation.index):
        raise ValueError("Correlation row alignment failure")

    if not exposure.index.equals(correlation.columns):
        raise ValueError("Correlation column alignment failure")

    x = exposure.to_numpy(dtype=float)

    return float(
        x @ correlation.to_numpy(dtype=float) @ x
    )


def evaluate_risk(
    exposure: pd.Series,
    correlation: pd.DataFrame,
    capital: float,
    economic_vol_target: float,
    nominal_vol_target: float,
) -> dict:

    variance = evaluate_variance(
        exposure,
        correlation,
    )

    # An indefinite native matrix can produce negative
    # variance. Preserve that fact rather than hide it.
    if variance < -1e-12:
        volatility = None
    else:
        volatility = math.sqrt(max(variance, 0.0))

    gross = float(exposure.abs().sum())

    result = {
        "annual_variance": variance,
        "annual_vol_pct": None,
        "daily_vol_pct": None,
        "daily_vol_cash": None,
        "gaussian_var95_pct": None,
        "gaussian_var99_pct": None,
        "gaussian_var95_cash": None,
        "gaussian_var99_cash": None,
        "gross_standalone_vol_pct": gross * 100,
        "diversification_ratio": None,
        "economic_target_utilisation_pct": None,
        "nominal_target_utilisation_pct": None,
    }

    if volatility is None:
        return result

    daily = volatility / ROOT_BDAYS_INYEAR

    result.update({
        "annual_vol_pct": volatility * 100,
        "daily_vol_pct": daily * 100,
        "daily_vol_cash": daily * capital,
        "gaussian_var95_pct":
            daily * GAUSSIAN_Z95 * 100,
        "gaussian_var99_pct":
            daily * GAUSSIAN_Z99 * 100,
        "gaussian_var95_cash":
            daily * GAUSSIAN_Z95 * capital,
        "gaussian_var99_cash":
            daily * GAUSSIAN_Z99 * capital,
        "diversification_ratio":
            gross / volatility if volatility > 0 else None,
        "economic_target_utilisation_pct":
            volatility * 10000 / economic_vol_target,
        "nominal_target_utilisation_pct":
            volatility * 10000 / nominal_vol_target,
    })

    return result


def evaluate_asset_class_risk(
    exposures: pd.DataFrame,
    correlation: pd.DataFrame,
    snapshot: PortfolioSnapshot,
    economic_vol_target: float,
    portfolio_assessment: dict,
) -> dict:
    """Evaluate standalone asset-class sub-portfolios.

    Risk remains expressed relative to total decision capital.

    No new covariance estimation is performed. Each asset class
    uses the corresponding subset of the supplied common
    correlation matrix.
    """

    classifications = snapshot.positions.asset_class

    if not classifications.index.equals(exposures.index):
        raise ValueError("Asset-class alignment failure")

    asset_classes = sorted(
        classifications.unique().tolist()
    )

    by_asset_class = {}

    classified_instruments = []

    for asset_class in asset_classes:

        instruments = classifications[
            classifications.eq(asset_class)
        ].index.tolist()

        classified_instruments.extend(instruments)

        sub_correlation = correlation.loc[
            instruments,
            instruments,
        ]

        sub_exposures = exposures.loc[
            instruments,
            list(PORTFOLIOS),
        ]

        class_result = {
            "universe_instruments": len(instruments),
            "instruments": instruments,
            "portfolios": {},
        }

        for name in PORTFOLIOS:

            assessment = evaluate_risk(
                sub_exposures[name],
                sub_correlation,
                snapshot.capital,
                economic_vol_target,
                snapshot.nominal_vol_target,
            )

            holdings = snapshot.positions.loc[
                instruments,
                name,
            ]

            assessment.update({
                "nonzero_instruments":
                    int(holdings.ne(0).sum()),
                "long_instruments":
                    int(holdings.gt(0).sum()),
                "short_instruments":
                    int(holdings.lt(0).sum()),
            })

            class_result["portfolios"][name] = assessment

        by_asset_class[asset_class] = class_result

    if sorted(classified_instruments) != sorted(exposures.index):
        raise ValueError(
            "Asset-class partition does not reconcile "
            "with instrument universe"
        )

    aggregate = {}

    for name in PORTFOLIOS:

        assessments = [
            item["portfolios"][name]
            for item in by_asset_class.values()
        ]

        standalone_vols = [
            item["annual_vol_pct"]
            for item in assessments
        ]

        standalone_variance_sum = sum(
            item["annual_variance"]
            for item in assessments
        )

        standalone_vol_sum = (
            sum(standalone_vols)
            if all(v is not None for v in standalone_vols)
            else None
        )

        total = portfolio_assessment[name]

        total_vol = total["annual_vol_pct"]
        total_variance = total["annual_variance"]

        cross_asset_diversification_ratio = None

        if (
            standalone_vol_sum is not None
            and total_vol is not None
            and total_vol > 0
        ):
            cross_asset_diversification_ratio = (
                standalone_vol_sum / total_vol
            )

        # Exact variance identity:
        #
        # total variance =
        # sum of standalone asset-class variances
        # + sum of cross-asset covariance terms.
        #
        # The cross term includes both directions of
        # each off-diagonal asset-class covariance.

        cross_asset_variance = (
            total_variance - standalone_variance_sum
        )

        gross_standalone = sum(
            item["gross_standalone_vol_pct"]
            for item in assessments
        )

        gross_reference = total[
            "gross_standalone_vol_pct"
        ]

        if not math.isclose(
            gross_standalone,
            gross_reference,
            rel_tol=1e-10,
            abs_tol=1e-10,
        ):
            raise ValueError(
                f"Gross standalone risk reconciliation "
                f"failed for {name}"
            )

        nonzero_instruments = sum(
            item["nonzero_instruments"]
            for item in assessments
        )

        if nonzero_instruments != int(
            snapshot.positions[name].ne(0).sum()
        ):
            raise ValueError(
                f"Asset-class holdings reconciliation "
                f"failed for {name}"
            )

        aggregate[name] = {
            "sum_standalone_asset_class_vol_pct":
                standalone_vol_sum,
            "sum_standalone_asset_class_variance":
                standalone_variance_sum,
            "total_portfolio_vol_pct":
                total_vol,
            "total_portfolio_variance":
                total_variance,
            "cross_asset_variance_term":
                cross_asset_variance,
            "cross_asset_diversification_ratio":
                cross_asset_diversification_ratio,
            "gross_standalone_vol_pct":
                gross_standalone,
            "nonzero_instruments":
                nonzero_instruments,
        }

    return {
        "method":
            "standalone_asset_class_subportfolio_risk",
        "capital_basis":
            "total_strategy_decision_capital",
        "classification_source":
            "diagInstruments.get_asset_class",
        "asset_class_count":
            len(asset_classes),
        "by_asset_class":
            by_asset_class,
        "aggregate":
            aggregate,
    }


def evaluate_portfolios(
    exposures: pd.DataFrame,
    correlation: pd.DataFrame,
    snapshot: PortfolioSnapshot,
    economic_vol_target: float,
) -> dict:

    def evaluate(exposure):
        return evaluate_risk(
            exposure,
            correlation,
            snapshot.capital,
            economic_vol_target,
            snapshot.nominal_vol_target,
        )

    portfolios = {
        name: evaluate(exposures[name])
        for name in PORTFOLIOS
    }

    tracking_errors = {}

    for name, (left, right) in TRACKING_ERROR_PAIRS.items():

        difference = exposures[left] - exposures[right]

        result = evaluate(difference)

        left_vol = portfolios[left]["annual_vol_pct"]
        right_vol = portfolios[right]["annual_vol_pct"]
        te = result["annual_vol_pct"]

        implied_correlation = None

        if (
            left_vol is not None
            and right_vol is not None
            and te is not None
            and left_vol > 0
            and right_vol > 0
        ):
            implied_correlation = (
                left_vol**2 + right_vol**2 - te**2
            ) / (2 * left_vol * right_vol)

        tracking_errors[name] = {
            "left": left,
            "right": right,
            "annual_variance": result["annual_variance"],
            "annual_vol_pct": te,
            "daily_vol_pct": result["daily_vol_pct"],
            "daily_vol_cash": result["daily_vol_cash"],
            "implied_correlation": implied_correlation,
        }

    return {
        "portfolios": portfolios,
        "tracking_errors": tracking_errors,
        "asset_class_risk": evaluate_asset_class_risk(
            exposures,
            correlation,
            snapshot,
            economic_vol_target,
            portfolios,
        ),
    }


def repaired_model_comparison(
    risk: RiskSnapshot,
    exposures: pd.DataFrame,
    snapshot: PortfolioSnapshot,
    native: dict,
    economic_vol_target: float,
) -> dict:

    started = time.monotonic()

    with warnings.catch_warnings(record=True) as caught:

        warnings.simplefilter("always")

        repaired_estimate = (
            risk.correlation_estimate.make_psd()
        )

    repaired = repaired_estimate.as_pd().reindex(
        index=risk.correlation.index,
        columns=risk.correlation.columns,
    )

    diagnostics = matrix_diagnostics(repaired)

    if not diagnostics["psd_within_tolerance"]:
        raise ValueError("Diagnostic PSD repair failed")

    difference = (
        repaired - risk.correlation
    ).to_numpy(dtype=float)

    result = evaluate_portfolios(
        exposures,
        repaired,
        snapshot,
        economic_vol_target,
    )

    changes = {}

    for group in ("portfolios", "tracking_errors"):

        changes[group] = {}

        for name, assessment in result[group].items():

            before = native[group][name]["annual_vol_pct"]
            after = assessment["annual_vol_pct"]

            changes[group][name] = (
                after - before
                if before is not None and after is not None
                else None
            )

    return {
        "model": "reporting_only_psd_repaired_diagnostic",
        "method": "correlationEstimate.make_psd",
        "diagnostics": diagnostics,
        "repair": {
            "duration_seconds":
                time.monotonic() - started,
            "frobenius_distance":
                float(np.linalg.norm(difference, ord="fro")),
            "maximum_absolute_correlation_change":
                float(np.abs(difference).max()),
            "rms_correlation_change":
                float(np.sqrt(np.mean(difference**2))),
            "warnings": [
                {
                    "category": item.category.__name__,
                    "message": str(item.message).strip(),
                }
                for item in caught
            ],
        },
        "assessment": result,
        "annual_vol_change_pp": changes,
    }


def build_report(
    strategy: str,
    economic_vol_target: float,
    include_psd_comparison: bool,
) -> dict:

    started = time.monotonic()

    with dataBlob(log_name="mxm_risk_report") as data:

        backtest = dataBacktest(data).get_most_recent_backtest(
            strategy
        )

        snapshot = extract_portfolio_snapshot(
            data,
            backtest,
            strategy,
        )

        risk = extract_risk_snapshot(
            backtest,
            snapshot,
        )

        exposures = calculate_exposures(
            snapshot,
            risk,
        )

        native = evaluate_portfolios(
            exposures,
            risk.correlation,
            snapshot,
            economic_vol_target,
        )

        reconstructed_ideal = (
            native["portfolios"]["ideal"]["annual_vol_pct"]
        )

        cached_ideal = risk.provenance["cached_ideal_vol_pct"]

        cached_difference = (
            reconstructed_ideal - cached_ideal
            if reconstructed_ideal is not None else None
        )

        report_warnings = []

        if not risk.diagnostics["psd_within_tolerance"]:
            report_warnings.append(
                "Native correlation matrix is not PSD. "
                "Native risk evaluations are diagnostic "
                "and are not guaranteed to define valid "
                "portfolio risk for arbitrary holdings."
            )

        if (
            cached_difference is None
            or abs(cached_difference) > 0.01
        ):
            report_warnings.append(
                "Reconstructed ideal risk differs from "
                "cached native strategy risk."
            )

        report = {
            "schema_version": SCHEMA_VERSION,
            "status": "complete",
            "generated_at_utc":
                datetime.now(UTC).isoformat(),
            "information_state": {
                "strategy": snapshot.strategy,
                "decision_id": snapshot.decision_id,
                "risk_date": str(snapshot.risk_date),
                "decision_capital": snapshot.capital,
                "base_currency": snapshot.base_currency,
                "nominal_vol_target_pct":
                    snapshot.nominal_vol_target,
                "economic_vol_target_pct":
                    economic_vol_target,
                "capital_basis":
                    "persisted_strategy_decision_capital",
                "actual_positions_source":
                    "internal_production_strategy_positions",
            },
            "coverage": snapshot.coverage,
            "reconciliation": snapshot.reconciliation,
            "portfolio_counts": portfolio_counts(snapshot),
            "risk_model": {
                "provenance": risk.provenance,
                "diagnostics": risk.diagnostics,
                "cached_ideal_risk_difference_pp":
                    cached_difference,
            },
            "native_assessment": native,
            "psd_comparison": None,
            "warnings": report_warnings,
            "methodology": {
                "var":
                    "zero_mean_gaussian_analytical_approximation",
                "tracking_error":
                    "volatility_of_difference_portfolio",
                "volatility_units":
                    "annualised_percentage_of_decision_capital",
                "covariance":
                    "reconstructed_strategy_internal_model",
                "actual_holdings":
                    "latest_internal_positions_at_extraction",
                "historical_calibration": "not_yet_implemented",
                "signal_risk": "not_yet_implemented",
                "asset_class_risk": "standalone_subportfolio_common_covariance",
            },
        }

        if include_psd_comparison:
            report["psd_comparison"] = (
                repaired_model_comparison(
                    risk,
                    exposures,
                    snapshot,
                    native,
                    economic_vol_target,
                )
            )

    if report_warnings:
        report["status"] = "complete_with_warnings"

    report["duration_seconds"] = time.monotonic() - started

    return report


def print_section(title: str) -> None:

    print()
    print(title)
    print("-" * len(title))


def print_mapping(values: dict) -> None:

    for key, value in values.items():
        print(f"{key:43s}: {value}")


def print_asset_class_risk(assessment: dict) -> None:

    print_section(
        "STANDALONE ASSET-CLASS RISK (annualised vol %)"
    )

    asset_risk = assessment["asset_class_risk"]

    rows = {}

    for asset_class, item in (
        asset_risk["by_asset_class"].items()
    ):
        rows[asset_class] = {
            name: item["portfolios"][name]["annual_vol_pct"]
            for name in PORTFOLIOS
        }

    rows["SUM STANDALONE"] = {
        name: asset_risk["aggregate"][name][
            "sum_standalone_asset_class_vol_pct"
        ]
        for name in PORTFOLIOS
    }

    rows["TOTAL PORTFOLIO"] = {
        name: asset_risk["aggregate"][name][
            "total_portfolio_vol_pct"
        ]
        for name in PORTFOLIOS
    }

    print(
        pd.DataFrame.from_dict(rows, orient="index")
        .round(4)
        .to_string()
    )

    print_section("CROSS-ASSET DIVERSIFICATION")

    aggregate = pd.DataFrame(
        asset_risk["aggregate"]
    )

    print(aggregate.round(6).to_string())

    print_section("NONZERO INSTRUMENTS BY ASSET CLASS")

    counts = {
        asset_class: {
            name: item["portfolios"][name][
                "nonzero_instruments"
            ]
            for name in PORTFOLIOS
        }
        for asset_class, item in (
            asset_risk["by_asset_class"].items()
        )
    }

    print(
        pd.DataFrame.from_dict(counts, orient="index")
        .to_string()
    )

    print()
    print(
        "Standalone asset-class volatility is not "
        "additive portfolio risk attribution."
    )


def print_assessment(assessment: dict) -> None:

    portfolio_table = pd.DataFrame(
        assessment["portfolios"]
    )

    print(portfolio_table.round(6).to_string())

    print_section("TRACKING ERROR")

    tracking_table = pd.DataFrame(
        assessment["tracking_errors"]
    ).T

    print(tracking_table.to_string())

    print_asset_class_risk(assessment)


def render_text(report: dict) -> None:

    print("=" * 76)
    print("MXM PRODUCTION RISK REPORT")
    print(f"Schema version: {report['schema_version']}")
    print(f"Generated: {report['generated_at_utc']}")
    print(f"Status: {report['status']}")
    print("=" * 76)

    print_section("INFORMATION STATE")
    print_mapping(report["information_state"])

    print_section("UNIVERSE COVERAGE")
    print_mapping(report["coverage"])

    print_section("PORTFOLIO RECONCILIATION")
    print_mapping(report["reconciliation"])

    print_section("PORTFOLIO COMPOSITION")
    print(
        pd.DataFrame(
            report["portfolio_counts"]
        ).to_string()
    )

    print_section("RISK MODEL PROVENANCE")
    print_mapping(report["risk_model"]["provenance"])

    print_section("NATIVE CORRELATION DIAGNOSTICS")
    print_mapping(report["risk_model"]["diagnostics"])

    print(
        "Cached ideal risk difference (pp):",
        report["risk_model"]["cached_ideal_risk_difference_pp"],
    )

    print_section("NATIVE PORTFOLIO RISK")
    print_assessment(report["native_assessment"])

    comparison = report["psd_comparison"]

    if comparison is not None:

        print_section("PSD-REPAIRED DIAGNOSTIC COMPARISON")

        print(
            "Reporting-only analytical variant. "
            "Not the production investment engine risk model."
        )

        print_mapping(comparison["diagnostics"])
        print_mapping(comparison["repair"])

        print_section("PSD-REPAIRED PORTFOLIO RISK")
        print_assessment(comparison["assessment"])

        print_section("PSD REPAIR VOLATILITY IMPACT (pp)")

        for group, values in (
            comparison["annual_vol_change_pp"].items()
        ):
            print(group)
            print(pd.Series(values).round(6).to_string())

    print_section("METHODOLOGY")
    print_mapping(report["methodology"])

    if report["warnings"]:

        print_section("WARNINGS")

        for message in report["warnings"]:
            print(f"WARNING: {message}")

    print()
    print(
        f"Report completed in "
        f"{report['duration_seconds']:.2f}s"
    )


def json_default(value):

    if isinstance(value, np.generic):
        return value.item()

    if isinstance(value, (datetime, pd.Timestamp)):
        return value.isoformat()

    return str(value)


def parse_args(argv=None):

    parser = argparse.ArgumentParser(
        description=__doc__
    )

    parser.add_argument(
        "--strategy",
        default=DEFAULT_STRATEGY,
    )

    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
    )

    parser.add_argument(
        "--economic-vol-target",
        type=float,
        default=DEFAULT_ECONOMIC_VOL_TARGET,
        help="Economic annual volatility objective in percent",
    )

    parser.add_argument(
        "--no-psd-comparison",
        action="store_true",
        help="Omit the reporting-only PSD repair diagnostic",
    )

    args = parser.parse_args(argv)

    if (
        not math.isfinite(args.economic_vol_target)
        or args.economic_vol_target <= 0
    ):
        parser.error(
            "--economic-vol-target must be finite and positive"
        )

    return args


def main(argv=None) -> int:

    args = parse_args(argv)

    # Native logging and progress bars must never contaminate
    # the machine-readable report on stdout.
    with contextlib.redirect_stdout(sys.stderr):

        report = build_report(
            strategy=args.strategy,
            economic_vol_target=args.economic_vol_target,
            include_psd_comparison=not args.no_psd_comparison,
        )

    if args.format == "json":

        print(
            json.dumps(
                report,
                indent=2,
                default=json_default,
                allow_nan=False,
            )
        )

    else:
        render_text(report)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
