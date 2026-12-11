"""Standalone MXM production signal report.

Extract native signal histories from the restored strategy state,
and produce cross-sectional summaries and historical facet plots.

No changes are made to production strategy state, positions,
configuration or orders.

Historical series are reconstructed from the saved strategy state.
They are not an immutable archive of historical production decisions.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import re
import sys
import time

from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
import matplotlib.dates as mdates

from matplotlib.backends.backend_pdf import PdfPages
from matplotlib.lines import Line2D
from matplotlib.patches import Patch

with contextlib.redirect_stdout(sys.stderr):
    from sysdata.data_blob import dataBlob
    from sysproduction.data.backtest import dataBacktest
    from sysproduction.data.instruments import diagInstruments


SCHEMA_VERSION = "0.3.0"

DEFAULT_STRATEGY = "mxm_v01"
DEFAULT_WINDOW_DAYS = 30

DEFAULT_OUTPUT_DIR = Path(
    "/srv/mxm/pysystemtrade/reports/signals"
)

PERCENTILES = {
    "p05": 0.05,
    "p25": 0.25,
    "p50": 0.50,
    "p75": 0.75,
    "p90": 0.90,
}

METRICS = (
    "raw",
    "scaled",
    "capped",
    "weight",
    "weighted",
)

METRIC_LABELS = {
    "raw": "Raw forecast",
    "scaled": "Scaled forecast",
    "capped": "Capped forecast",
    "weight": "Forecast weight (%)",
    "weighted": "Weighted forecast contribution",
}

WEIGHT_TOLERANCE = 1e-12
ATTRIBUTION_TOLERANCE = 1e-10

HORIZONS = (
    "1d",
    "3d",
    "5d",
    "mtd",
    "ytd",
)


FACET_COLUMNS = 4
FACET_ROWS = 5
FACETS_PER_PAGE = FACET_COLUMNS * FACET_ROWS


def as_series(value, name: str) -> pd.Series:
    """Normalise native one-dimensional forecast objects."""

    if isinstance(value, pd.DataFrame):
        if value.shape[1] != 1:
            raise ValueError(
                f"{name}: expected one column, "
                f"received {value.shape[1]}"
            )
        value = value.iloc[:, 0]

    if not isinstance(value, pd.Series):
        raise TypeError(
            f"{name}: expected pandas Series, "
            f"received {type(value).__name__}"
        )

    result = value.astype(float).copy()

    result.index = pd.DatetimeIndex(
        pd.to_datetime(result.index)
    )

    if result.index.tz is not None:
        result.index = (
            result.index.tz_convert("UTC")
            .tz_localize(None)
        )

    if not result.index.is_unique:
        raise ValueError(
            f"{name}: duplicate observation timestamps"
        )

    result = result.sort_index()
    result.name = name

    if np.isinf(result.to_numpy()).any():
        raise ValueError(f"{name}: infinite values")

    return result


def get_signal_names(system) -> list[str]:

    return sorted(system.rules.trading_rules().keys())


def extract_signal_history(
    system,
    instrument: str,
    signal: str,
    as_of: pd.Timestamp,
) -> pd.DataFrame | None:
    """Extract native signal stages on the combination clock."""

    combination = system.combForecast
    scale_cap = system.forecastScaleCap

    weighted_frame = (
        combination.get_weighted_forecasts_without_multiplier(
            instrument
        )
    )

    # The rule need not be applicable to every instrument.
    if signal not in weighted_frame.columns:
        return None

    weighted = as_series(
        weighted_frame[signal],
        "weighted",
    )

    index = weighted.index
    index = index[index <= as_of]

    if index.empty:
        return None

    weighted = weighted.reindex(index)

    weights_frame = combination.get_forecast_weights(
        instrument
    )

    if signal not in weights_frame.columns:
        raise ValueError(
            f"{instrument}/{signal}: "
            "weighted forecast exists without forecast weight"
        )

    weight = as_series(
        weights_frame[signal],
        "weight",
    ).reindex(index, method="ffill")

    raw = as_series(
        system.rules.get_raw_forecast(
            instrument,
            signal,
        ),
        "raw",
    ).reindex(index, method="ffill")

    scaled = as_series(
        scale_cap.get_scaled_forecast(
            instrument,
            signal,
        ),
        "scaled",
    ).reindex(index, method="ffill")

    # Use the same capped forecast collection as the
    # native forecast combination stage.
    rule_list = combination.get_trading_rule_list(
        instrument
    )

    capped_frame = combination.get_all_forecasts(
        instrument,
        rule_list,
    )

    if signal not in capped_frame.columns:
        raise ValueError(
            f"{instrument}/{signal}: "
            "missing native capped forecast"
        )

    capped = as_series(
        capped_frame[signal],
        "capped",
    ).reindex(index)

    history = pd.DataFrame({
        "raw": raw,
        "scaled": scaled,
        "capped": capped,
        "weight": weight,
        "weighted": weighted,
    })

    history.index.name = "observation"

    # Reconcile the actual native weighted forecast.
    # Forecast weights are fractions at this stage.
    reconstructed = (
        history["capped"] * history["weight"]
    )

    expected = history["weighted"]

    if not reconstructed.isna().equals(expected.isna()):
        raise ValueError(
            f"{instrument}/{signal}: "
            "weighted forecast availability mismatch"
        )

    valid = expected.notna()

    if not np.allclose(
        reconstructed.loc[valid].to_numpy(),
        expected.loc[valid].to_numpy(),
        rtol=1e-9,
        atol=1e-10,
    ):
        difference = (
            reconstructed.loc[valid]
            - expected.loc[valid]
        ).abs().max()

        raise ValueError(
            f"{instrument}/{signal}: "
            f"weighted forecast reconciliation failed "
            f"(max error {difference})"
        )

    history["forecast_available"] = (
        history["capped"].notna()
    )

    history["allocated"] = (
        history["weight"].abs() > WEIGHT_TOLERANCE
    )

    # Display and export weights in percentage units.
    history["weight"] *= 100.0

    return history


def historical_statistics(
    series: pd.Series,
) -> dict:

    observations = series.dropna()

    if observations.empty:
        return {
            "observations": 0,
            "first": None,
            "last": None,
            **{
                name: None
                for name in PERCENTILES
            },
        }

    result = {
        "observations": len(observations),
        "first": str(observations.index[0]),
        "last": str(observations.index[-1]),
    }

    for name, percentile in PERCENTILES.items():

        result[name] = float(
            observations.quantile(percentile)
        )

    return result


def normalise_observation_clock(index) -> pd.DatetimeIndex:

    clock = pd.DatetimeIndex(pd.to_datetime(index))

    if clock.tz is not None:
        clock = clock.tz_convert("UTC").tz_localize(None)

    return clock.unique().sort_values()


def get_reference_observations(
    clock: pd.DatetimeIndex,
    as_of: pd.Timestamp,
) -> dict:

    clock = normalise_observation_clock(clock)
    clock = clock[clock <= as_of]

    if clock.empty or clock[-1] != as_of:
        raise ValueError(
            "Decision observation not found in strategy clock"
        )

    references = {}

    for days in (1, 3, 5):

        references[f"{days}d"] = (
            clock[-(days + 1)]
            if len(clock) > days
            else None
        )

    month_start = as_of.normalize().replace(day=1)

    year_start = as_of.normalize().replace(
        month=1,
        day=1,
    )

    for horizon, boundary in (
        ("mtd", month_start),
        ("ytd", year_start),
    ):

        previous = clock[clock < boundary]

        references[horizon] = (
            previous[-1]
            if len(previous)
            else None
        )

    return references


def get_observation_value(
    history: pd.DataFrame,
    observation: pd.Timestamp | None,
    metric: str,
) -> float | None:

    # Deliberately do not substitute earlier observations.
    if observation is None:
        return None

    if observation not in history.index:
        return None

    value = history.at[observation, metric]

    if pd.isna(value):
        return None

    value = float(value)

    if not math.isfinite(value):
        raise ValueError(
            f"Non-finite observation: "
            f"{observation}/{metric}"
        )

    return value


def calculate_weighted_change_attribution(
    forecast_now: float,
    forecast_reference: float,
    weight_now_pct: float,
    weight_reference_pct: float,
) -> tuple[float, float]:

    weight_now = weight_now_pct / 100.0
    weight_reference = weight_reference_pct / 100.0

    signal_effect = (
        0.5 * (weight_now + weight_reference)
        * (forecast_now - forecast_reference)
    )

    allocation_effect = (
        0.5 * (forecast_now + forecast_reference)
        * (weight_now - weight_reference)
    )

    return signal_effect, allocation_effect


def build_signal_evolution(
    signal: str,
    summaries: list[dict],
    histories: dict[str, pd.DataFrame],
    clock: pd.DatetimeIndex,
    as_of: pd.Timestamp,
) -> dict:

    references = get_reference_observations(
        clock,
        as_of,
    )

    rows = []

    diagnostics = {
        horizon: {
            "reference_observation": (
                str(references[horizon])
                if references[horizon] is not None
                else None
            ),
            "attribution_complete": 0,
            "attribution_unavailable": 0,
            "max_abs_reconciliation_error": 0.0,
            "available_deltas": {
                metric: 0
                for metric in METRICS
            },
        }
        for horizon in HORIZONS
    }

    for summary in summaries:

        instrument = summary["instrument"]
        history = histories[instrument]

        row = {
            "signal": signal,
            "instrument": instrument,
            "asset_class": summary["asset_class"],
            "observation": str(as_of),
            "latest_available_observation":
                summary["observation"],
            "current_observation_present":
                bool(as_of in history.index),
        }

        current_values = {
            metric: get_observation_value(
                history,
                as_of,
                metric,
            )
            for metric in METRICS
        }

        row.update(current_values)

        for horizon in HORIZONS:

            reference = references[horizon]

            row[f"reference_{horizon}"] = (
                str(reference)
                if reference is not None
                else None
            )

            row[f"reference_present_{horizon}"] = (
                reference is not None
                and reference in history.index
            )

            reference_values = {
                metric: get_observation_value(
                    history,
                    reference,
                    metric,
                )
                for metric in METRICS
            }

            for metric in METRICS:

                current = current_values[metric]
                previous = reference_values[metric]

                delta = (
                    current - previous
                    if current is not None
                    and previous is not None
                    else None
                )

                row[f"{metric}_reference_{horizon}"] = previous
                row[f"{metric}_delta_{horizon}"] = delta

                if delta is not None:
                    diagnostics[horizon][
                        "available_deltas"
                    ][metric] += 1

            inputs = (
                current_values["capped"],
                reference_values["capped"],
                current_values["weight"],
                reference_values["weight"],
            )

            weighted_delta = row[
                f"weighted_delta_{horizon}"
            ]

            if (
                all(value is not None for value in inputs)
                and weighted_delta is not None
            ):

                signal_effect, allocation_effect = (
                    calculate_weighted_change_attribution(
                        *inputs
                    )
                )

                residual = (
                    weighted_delta
                    - signal_effect
                    - allocation_effect
                )

                if not math.isclose(
                    weighted_delta,
                    signal_effect + allocation_effect,
                    rel_tol=1e-9,
                    abs_tol=ATTRIBUTION_TOLERANCE,
                ):
                    raise ValueError(
                        f"{instrument}/{signal}/{horizon}: "
                        "weighted change attribution failed; "
                        f"residual={residual}"
                    )

                diagnostics[horizon][
                    "attribution_complete"
                ] += 1

                diagnostics[horizon][
                    "max_abs_reconciliation_error"
                ] = max(
                    diagnostics[horizon][
                        "max_abs_reconciliation_error"
                    ],
                    abs(residual),
                )

            else:

                signal_effect = None
                allocation_effect = None
                residual = None

                diagnostics[horizon][
                    "attribution_unavailable"
                ] += 1

            row[
                f"weighted_signal_effect_{horizon}"
            ] = signal_effect

            row[
                f"weighted_allocation_effect_{horizon}"
            ] = allocation_effect

            row[
                f"weighted_attribution_residual_{horizon}"
            ] = residual

        rows.append(row)

    return {
        "methodology": {
            "clock": "common_strategy_observation_clock",
            "daily_horizons":
                "previous_n_strategy_observations",
            "calendar_horizons":
                "last_strategy_observation_before_period",
            "delta":
                "current_minus_reference",
            "weight_delta_units":
                "percentage_points",
            "weighted_attribution":
                "symmetric_two_factor_exact_decomposition",
            "missing_reference":
                "unavailable_no_timestamp_substitution",
            "history":
                "restored_strategy_state_reconstruction",
        },
        "horizons": list(HORIZONS),
        "references": {
            horizon: (
                str(reference)
                if reference is not None
                else None
            )
            for horizon, reference in references.items()
        },
        "diagnostics": diagnostics,
        "rows": rows,
    }


def extract_report(
    strategy: str,
    signal: str,
    window_days: int,
    start_date: str | None,
) -> dict:

    started = time.monotonic()

    histories = {}
    summaries = []
    excluded = []

    with dataBlob(log_name="mxm_signal_report") as data:

        backtest = dataBacktest(
            data
        ).get_most_recent_backtest(strategy)

        system = backtest.system

        signals = get_signal_names(system)

        if signal not in signals:
            raise ValueError(
                f"Unknown signal {signal!r}. "
                f"Available signals: {', '.join(signals)}"
            )

        observation_clock = normalise_observation_clock(
            system.portfolio.common_index()
        )

        if observation_clock.empty:
            raise ValueError("Empty strategy observation clock")

        as_of = observation_clock[-1]

        if as_of.tzinfo is not None:
            as_of = (
                as_of.tz_convert("UTC")
                .tz_localize(None)
            )

        if start_date is None:
            start = as_of - pd.Timedelta(
                days=window_days
            )
        else:
            start = pd.Timestamp(start_date)

        if start > as_of:
            raise ValueError(
                "Display start is after decision observation"
            )

        instruments = sorted(
            system.get_instrument_list()
        )

        instrument_data = diagInstruments(data)

        for number, instrument in enumerate(
            instruments,
            start=1,
        ):

            print(
                f"[{number:3d}/{len(instruments)}] "
                f"{instrument}: {signal}",
                file=sys.stderr,
            )

            history = extract_signal_history(
                system,
                instrument,
                signal,
                as_of,
            )

            if history is None or history.empty:

                excluded.append({
                    "instrument": instrument,
                    "reason": "no_native_signal_history",
                })

                continue

            recent = history.loc[
                (history.index >= start)
                & (history.index <= as_of)
            ]

            if recent.empty:

                excluded.append({
                    "instrument": instrument,
                    "reason": "no_recent_observations",
                })

                continue

            # Nonzero signal allocation during the window.
            # Do not exclude an allocated signal merely
            # because its current forecast happens to be zero.
            if not recent["allocated"].any():

                excluded.append({
                    "instrument": instrument,
                    "reason": "zero_weight_throughout_window",
                })

                continue

            asset_class = instrument_data.get_asset_class(
                instrument
            )

            if (
                not isinstance(asset_class, str)
                or not asset_class.strip()
            ):
                raise ValueError(
                    f"Invalid asset class for {instrument}"
                )

            current = recent.iloc[-1]

            statistics = {
                metric: historical_statistics(
                    history[metric]
                )
                for metric in METRICS
            }

            summary = {
                "instrument": instrument,
                "asset_class": asset_class,
                "observation": str(recent.index[-1]),
                "stale_relative_to_as_of": bool(
                    recent.index[-1] < as_of
                ),
                "forecast_available": bool(
                    current["forecast_available"]
                ),
                "allocated": bool(
                    current["allocated"]
                ),
                "historical_statistics": statistics,
            }

            for metric in METRICS:

                value = current[metric]

                summary[metric] = (
                    float(value)
                    if pd.notna(value)
                    else None
                )

                valid_history = (
                    history[metric].dropna()
                )

                if (
                    pd.notna(value)
                    and not valid_history.empty
                ):
                    # Midrank empirical percentile.
                    lower = (
                        valid_history < value
                    ).mean()

                    equal = (
                        valid_history == value
                    ).mean()

                    summary[
                        f"{metric}_percentile_rank"
                    ] = float(
                        100 * (lower + 0.5 * equal)
                    )
                else:
                    summary[
                        f"{metric}_percentile_rank"
                    ] = None

            histories[instrument] = history
            summaries.append(summary)

    if not summaries:
        raise ValueError(
            "No eligible instruments for selected signal "
            "and display window"
        )

    def sort_key(item):

        weighted = item["weighted"]

        magnitude = (
            abs(weighted)
            if weighted is not None
            else -1.0
        )

        return (
            item["asset_class"],
            -magnitude,
            item["instrument"],
        )

    summaries.sort(key=sort_key)

    evolution = build_signal_evolution(
        signal=signal,
        summaries=summaries,
        histories=histories,
        clock=observation_clock,
        as_of=as_of,
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "strategy": strategy,
        "signal": signal,
        "decision_id": str(backtest.timestamp),
        "as_of": str(as_of),
        "display_start": str(start),
        "generated_at_utc": datetime.now(
            UTC
        ).isoformat(),
        "universe_instruments": len(instruments),
        "included_instruments": len(summaries),
        "excluded_instruments": excluded,
        "summaries": summaries,
        "evolution": evolution,
        "histories": histories,
        "extraction_seconds":
            time.monotonic() - started,
        "methodology": {
            "history":
                "restored_strategy_state_reconstruction",
            "weighted":
                "native_capped_forecast_times_forecast_weight",
            "weighted_stage":
                "before_forecast_diversification_multiplier",
            "weight_units": "percent",
            "selection":
                "nonzero_forecast_weight_during_display_window",
            "percentile_reference":
                "full_available_history_through_as_of",
            "percentile_rank":
                "empirical_midrank",
            "missing_values":
                "preserved_not_replaced_with_zero",
            "alignment":
                "native_combination_clock",
        },
    }


def format_value(value: float | None) -> str:

    if value is None or not math.isfinite(value):
        return "NA"

    return f"{value:.3f}"


def plot_facet(
    ax,
    summary: dict,
    history: pd.DataFrame,
    metric: str,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> None:

    recent = history.loc[start:end, metric]

    stats = summary["historical_statistics"][metric]

    if stats["p05"] is not None:

        ax.axhspan(
            stats["p05"],
            stats["p90"],
            color="#7398BE",
            alpha=0.13,
            linewidth=0,
        )

        ax.axhspan(
            stats["p25"],
            stats["p75"],
            color="#7398BE",
            alpha=0.27,
            linewidth=0,
        )

        ax.axhline(
            stats["p50"],
            color="#687B8F",
            linestyle="--",
            linewidth=0.9,
        )

    ax.axhline(
        0,
        color="#777777",
        linewidth=0.7,
        alpha=0.65,
    )

    ax.plot(
        recent.index,
        recent.to_numpy(),
        color="#175B9B",
        linewidth=1.5,
    )

    valid = recent.dropna()

    if not valid.empty:

        ax.scatter(
            valid.index[-1],
            valid.iloc[-1],
            color="#175B9B",
            s=13,
            zorder=4,
        )

    value = format_value(summary[metric])
    weight = format_value(summary["weight"])

    percentile = summary[
        f"{metric}_percentile_rank"
    ]

    percentile_text = (
        f"P{percentile:.0f}"
        if percentile is not None
        else "PNA"
    )

    stale_marker = (
        " *"
        if summary["stale_relative_to_as_of"]
        else ""
    )

    ax.set_title(
        f"{summary['instrument']} | "
        f"{summary['asset_class']}{stale_marker}\n"
        f"{value} | {percentile_text} | "
        f"W {weight}%",
        fontsize=9,
        loc="left",
    )

    ax.set_xlim(start, end + pd.Timedelta(hours=12))

    locator = mdates.AutoDateLocator(
        minticks=2,
        maxticks=4,
    )

    ax.xaxis.set_major_locator(locator)

    ax.xaxis.set_major_formatter(
        mdates.DateFormatter("%d %b")
    )

    ax.tick_params(
        axis="both",
        labelsize=8,
    )

    ax.grid(
        axis="y",
        color="#D5D5D5",
        linewidth=0.5,
        alpha=0.6,
    )

    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)

    if metric == "capped":
        # Common scale for capped signal comparison.
        # Keep the complete observed range if the native
        # strategy uses a nonstandard forecast cap.
        observed = history[metric].dropna()

        bound = max(
            20.0,
            float(observed.abs().max())
            if not observed.empty else 20.0,
        )

        ax.set_ylim(
            -bound * 1.08,
            bound * 1.08,
        )


def write_facet_pdf(
    report: dict,
    metric: str,
    destination: Path,
) -> None:

    summaries = report["summaries"]
    histories = report["histories"]

    start = pd.Timestamp(
        report["display_start"]
    )

    end = pd.Timestamp(report["as_of"])

    pages = math.ceil(
        len(summaries) / FACETS_PER_PAGE
    )

    legend = [
        Line2D(
            [0], [0],
            color="#175B9B",
            linewidth=1.5,
            label="Recent history",
        ),
        Patch(
            facecolor="#7398BE",
            alpha=0.13,
            label="Historical P05-P90",
        ),
        Patch(
            facecolor="#7398BE",
            alpha=0.27,
            label="Historical P25-P75",
        ),
        Line2D(
            [0], [0],
            color="#687B8F",
            linestyle="--",
            label="Historical median",
        ),
    ]

    with PdfPages(destination) as pdf:

        for page in range(pages):

            offset = page * FACETS_PER_PAGE

            items = summaries[
                offset:offset + FACETS_PER_PAGE
            ]

            fig, axes = plt.subplots(
                FACET_ROWS,
                FACET_COLUMNS,
                figsize=(16.5, 11.7),
                squeeze=False,
            )

            try:

                for ax, item in zip(
                    axes.flat,
                    items,
                ):

                    plot_facet(
                        ax,
                        item,
                        histories[item["instrument"]],
                        metric,
                        start,
                        end,
                    )

                for ax in list(axes.flat)[len(items):]:
                    ax.set_visible(False)

                fig.suptitle(
                    f"MXM | {report['signal']} | "
                    f"{METRIC_LABELS[metric]}",
                    fontsize=17,
                    fontweight="bold",
                    x=0.045,
                    ha="left",
                    y=0.98,
                )

                fig.text(
                    0.045,
                    0.945,
                    f"Decision {report['decision_id']} | "
                    f"{start:%Y-%m-%d} to "
                    f"{end:%Y-%m-%d} | "
                    f"{len(summaries)} instruments | "
                    f"Page {page + 1}/{pages}",
                    fontsize=10,
                    color="#555555",
                )

                fig.legend(
                    handles=legend,
                    loc="upper center",
                    bbox_to_anchor=(0.5, 0.925),
                    ncol=4,
                    frameon=False,
                    fontsize=9,
                )

                fig.subplots_adjust(
                    left=0.055,
                    right=0.975,
                    bottom=0.065,
                    top=0.865,
                    hspace=0.85,
                    wspace=0.38,
                )

                fig.text(
                    0.045,
                    0.018,
                    "Historical percentiles use full "
                    "available reconstructed history. "
                    "* Latest observation predates report as-of.",
                    fontsize=8,
                    color="#666666",
                )

                pdf.savefig(fig)

            finally:
                plt.close(fig)


def write_outputs(
    report: dict,
    output_dir: Path,
    metric: str,
    include_plots: bool,
) -> list[Path]:

    destination = (
        output_dir
        / report["strategy"]
        / report["decision_id"]
        / report["signal"]
    )

    destination.mkdir(
        parents=True,
        exist_ok=True,
    )

    outputs = []

    current_rows = []

    for item in report["summaries"]:

        row = {
            key: value
            for key, value in item.items()
            if key != "historical_statistics"
        }

        for name, statistics in (
            item["historical_statistics"].items()
        ):
            for field, value in statistics.items():
                row[f"{name}_{field}"] = value

        current_rows.append(row)

    current = pd.DataFrame(current_rows)

    current_path = (
        destination / "current_snapshot.csv"
    )

    current.to_csv(
        current_path,
        index=False,
    )

    outputs.append(current_path)

    evolution_path = destination / "signal_evolution.csv"

    evolution_frame = pd.DataFrame(
        report["evolution"]["rows"]
    )

    evolution_frame.to_csv(
        evolution_path,
        index=False,
    )

    outputs.append(evolution_path)

    history_path = (
        destination / "signal_history.csv.gz"
    )

    combined_history = pd.concat(
        report["histories"],
        names=["instrument", "observation"],
    )

    combined_history.to_csv(
        history_path,
        compression="gzip",
    )

    outputs.append(history_path)

    metadata_path = destination / "metadata.json"

    metadata = {
        key: value
        for key, value in report.items()
        if key != "histories"
    }

    metadata_path.write_text(
        json.dumps(
            metadata,
            indent=2,
            allow_nan=False,
        )
        + "\n"
    )

    outputs.append(metadata_path)

    if include_plots:

        selected_metrics = (
            METRICS
            if metric == "all"
            else (metric,)
        )

        for name in selected_metrics:

            print(
                f"Rendering {name} facets...",
                file=sys.stderr,
            )

            plot_path = (
                destination / f"{name}_facets.pdf"
            )

            write_facet_pdf(
                report,
                name,
                plot_path,
            )

            outputs.append(plot_path)

    return outputs


def render_evolution_text(report: dict) -> None:

    evolution = report["evolution"]
    frame = pd.DataFrame(evolution["rows"])

    print()
    print("SIGNAL EVOLUTION REFERENCE OBSERVATIONS")
    print("-" * 76)

    diagnostics = []

    for horizon in HORIZONS:

        item = evolution["diagnostics"][horizon]

        diagnostics.append({
            "horizon": horizon.upper(),
            "reference": item["reference_observation"],
            "attributed": item["attribution_complete"],
            "unavailable": item["attribution_unavailable"],
            "max_residual":
                item["max_abs_reconciliation_error"],
        })

    print(
        pd.DataFrame(diagnostics)
        .to_string(index=False)
    )

    for metric in METRICS:

        columns = [
            "instrument",
            "asset_class",
            metric,
            *[
                f"{metric}_delta_{horizon}"
                for horizon in HORIZONS
            ],
        ]

        table = frame[columns].copy()

        table = table.rename(columns={
            metric: "Current",
            **{
                f"{metric}_delta_{horizon}":
                    f"d{horizon.upper()}"
                for horizon in HORIZONS
            },
        })

        print()
        print(
            f"SIGNAL EVOLUTION | "
            f"{METRIC_LABELS[metric].upper()}"
        )

        if metric == "weight":
            print("Changes in percentage points")

        print("-" * 76)

        print(
            table.round(4)
            .to_string(index=False, na_rep="NA")
        )

    for horizon in HORIZONS:

        columns = [
            "instrument",
            "asset_class",
            f"weighted_reference_{horizon}",
            "weighted",
            f"weighted_delta_{horizon}",
            f"weighted_signal_effect_{horizon}",
            f"weighted_allocation_effect_{horizon}",
            f"weighted_attribution_residual_{horizon}",
        ]

        table = frame[columns].copy()

        table.columns = [
            "instrument",
            "asset_class",
            "Reference",
            "Current",
            "Change",
            "Signal effect",
            "Allocation effect",
            "Residual",
        ]

        print()
        print(
            f"WEIGHTED FORECAST CHANGE ATTRIBUTION | "
            f"{horizon.upper()}"
        )

        print("-" * 76)

        print(
            table.round(6)
            .to_string(index=False, na_rep="NA")
        )


def render_text(
    report: dict,
    outputs: list[Path],
) -> None:

    print("=" * 76)
    print("MXM PRODUCTION SIGNAL REPORT")
    print("=" * 76)

    for field in (
        "schema_version",
        "strategy",
        "signal",
        "decision_id",
        "as_of",
        "display_start",
        "universe_instruments",
        "included_instruments",
        "extraction_seconds",
    ):
        print(f"{field:30s}: {report[field]}")

    print()
    print("EXCLUDED INSTRUMENTS")

    excluded = pd.DataFrame(
        report["excluded_instruments"]
    )

    if excluded.empty:
        print("None")
    else:
        print(
            excluded.groupby("reason")
            .size()
            .to_string()
        )

    current = pd.DataFrame(
        report["summaries"]
    )

    print()
    print("ASSET-CLASS COVERAGE")

    print(
        current.groupby("asset_class")
        .size()
        .to_string()
    )

    columns = [
        "instrument",
        "asset_class",
        "raw",
        "scaled",
        "capped",
        "weight",
        "weighted",
        "weighted_percentile_rank",
    ]

    print()
    print("CURRENT SIGNAL SNAPSHOT")
    print("-" * 76)

    print(
        current[columns]
        .round(4)
        .to_string(index=False)
    )

    print()
    print("LARGEST ABSOLUTE WEIGHTED CONTRIBUTIONS")

    ranked = current.assign(
        magnitude=current["weighted"].abs()
    ).sort_values(
        "magnitude",
        ascending=False,
    )

    print(
        ranked[columns]
        .head(10)
        .round(4)
        .to_string(index=False)
    )

    render_evolution_text(report)

    print()
    print("OUTPUT FILES")

    for path in outputs:

        print(
            f"{path} "
            f"({path.stat().st_size:,} bytes)"
        )


def parse_args(argv=None):

    parser = argparse.ArgumentParser(
        description=__doc__
    )

    parser.add_argument(
        "--strategy",
        default=DEFAULT_STRATEGY,
    )

    parser.add_argument(
        "--signal",
        help="Native trading-rule name",
    )

    parser.add_argument(
        "--list-signals",
        action="store_true",
    )

    parser.add_argument(
        "--metric",
        choices=(*METRICS, "all"),
        default="capped",
    )

    window = parser.add_mutually_exclusive_group()

    window.add_argument(
        "--window-days",
        type=int,
        default=DEFAULT_WINDOW_DAYS,
    )

    window.add_argument(
        "--start-date",
        help="Explicit display start date: YYYY-MM-DD",
    )

    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
    )

    parser.add_argument(
        "--no-plots",
        action="store_true",
    )

    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
    )

    args = parser.parse_args(argv)

    if args.window_days < 1:
        parser.error(
            "--window-days must be positive"
        )

    if not args.signal and not args.list_signals:
        parser.error(
            "--signal or --list-signals is required"
        )

    for value in (args.strategy, args.signal):

        if value is not None and not re.fullmatch(
            r"[A-Za-z0-9_-]+",
            value,
        ):
            parser.error(
                f"Invalid strategy or signal name: {value}"
            )

    return args


def main(argv=None) -> int:

    args = parse_args(argv)

    if args.list_signals:

        with contextlib.redirect_stdout(sys.stderr):

            with dataBlob(
                log_name="mxm_signal_report"
            ) as data:

                backtest = dataBacktest(
                    data
                ).get_most_recent_backtest(
                    args.strategy
                )

                signals = get_signal_names(
                    backtest.system
                )

        for signal in signals:
            print(signal)

        return 0

    started = time.monotonic()

    with contextlib.redirect_stdout(sys.stderr):

        report = extract_report(
            strategy=args.strategy,
            signal=args.signal,
            window_days=args.window_days,
            start_date=args.start_date,
        )

        outputs = write_outputs(
            report,
            args.output_dir,
            args.metric,
            include_plots=not args.no_plots,
        )

    if args.format == "json":

        summary = {
            key: value
            for key, value in report.items()
            if key != "histories"
        }

        summary["output_files"] = [
            str(path) for path in outputs
        ]

        summary["duration_seconds"] = (
            time.monotonic() - started
        )

        print(
            json.dumps(
                summary,
                indent=2,
                allow_nan=False,
            )
        )

    else:

        render_text(
            report,
            outputs,
        )

        print()
        print(
            f"Completed in "
            f"{time.monotonic() - started:.2f}s"
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
