"""Run MXM v0.1 and export reproducible daily backtest research datasets.

All PnL exports are in base currency, not percentage returns. Signal PnL is
PySystemTrade's weighted forecast accounting, not exact portfolio attribution.
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from shutil import copyfile
from typing import Protocol, cast

import matplotlib
import numpy as np
import pandas as pd

from sysdata.sim.csv_futures_sim_data import csvFuturesSimData
from systems.provided.mxm_v01.run_system import futures_system

matplotlib.use("Agg")

# Import pyplot only after selecting the noninteractive backend.
from matplotlib import pyplot as plt  # noqa: E402

LOGGER = logging.getLogger(__name__)
BUSINESS_DAYS_PER_YEAR = 256
PNL_KINDS = ("gross", "costs", "net")
CONFIG_PATH = Path(__file__).with_name("config.yaml")
REFERENCE_PATH = Path("data/futures/csvconfig/instrumentconfig.csv")


class Curve(Protocol):
    """Read-only interface to an upstream account curve."""

    @property
    def as_ts(self) -> pd.Series:
        """Return daily PnL in the curve's native units."""
        ...

    @property
    def gross(self) -> Curve:
        """Return gross accounting."""
        ...

    @property
    def costs(self) -> Curve:
        """Return transaction cost accounting."""
        ...

    @property
    def net(self) -> Curve:
        """Return net accounting."""
        ...


class CurveGroup(Curve, Protocol):
    """Account curve with individual constituent curves."""

    @property
    def dict_of_account_curves(self) -> Mapping[str, Curve]:
        """Return constituent curves keyed by instrument or rule."""
        ...


class Accounts(Protocol):
    """Accounting stage methods used by the research exporter."""

    def portfolio(self) -> CurveGroup:
        """Calculate the standard portfolio."""
        ...

    def optimised_portfolio(self) -> CurveGroup:
        """Calculate the dynamically optimised portfolio."""
        ...

    def get_buffered_position(self, instrument_code: str) -> pd.Series:
        """Return buffered contract holdings."""
        ...

    def pandl_for_instrument_rules(self, instrument_code: str) -> CurveGroup:
        """Calculate weighted forecast-level accounting."""
        ...


class PortfolioStage(Protocol):
    """Portfolio construction outputs used by the exporter."""

    def get_notional_position(self, instrument_code: str) -> pd.Series:
        """Return target contract holdings."""
        ...

    def get_instrument_weights(self) -> pd.DataFrame:
        """Return instrument weights."""
        ...

    def get_instrument_diversification_multiplier(self) -> pd.Series:
        """Return the instrument diversification multiplier."""
        ...


class ForecastStage(Protocol):
    """Combined forecast interface."""

    def get_combined_forecast(self, instrument_code: str) -> pd.Series:
        """Return the combined forecast."""
        ...


class PositionStage(Protocol):
    """Subsystem position interface."""

    def get_subsystem_position(self, instrument_code: str) -> pd.Series:
        """Return subsystem contract holdings."""
        ...


class OptimisedStage(Protocol):
    """Dynamic optimisation interface."""

    def get_optimised_position_df(self) -> pd.DataFrame:
        """Return optimised contract holdings."""
        ...


class StrategyConfig(Protocol):
    """Effective strategy configuration used by the exporter."""

    @property
    def notional_trading_capital(self) -> float:
        """Return notional base-currency capital."""
        ...

    @property
    def percentage_vol_target(self) -> float:
        """Return annualised volatility target in percent."""
        ...

    @property
    def base_currency(self) -> str:
        """Return the configured base currency."""
        ...


class TradingSystem(Protocol):
    """Explicit typed boundary around PySystemTrade's dynamic stages."""

    accounts: Accounts
    portfolio: PortfolioStage
    combForecast: ForecastStage
    positionSize: PositionStage
    optimisedPositions: OptimisedStage
    config: StrategyConfig

    def get_instrument_list(self) -> list[str]:
        """Return the active instrument universe."""
        ...


@dataclass(frozen=True, slots=True)
class Options:
    """Backtest execution options."""

    output: Path
    optimise: bool
    signals: bool
    source: str


@dataclass(frozen=True, slots=True)
class Exporter:
    """Write datasets and figures beneath one run directory."""

    root: Path
    capital: float
    currency: str

    def save(self, data: pd.DataFrame | pd.Series, name: str) -> None:
        """Write a CSV dataset with its original time index."""
        path = self.root / "data" / f"{name}.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        data.to_csv(path)
        LOGGER.info("Saved %s", path)

    def plot(self, data: pd.DataFrame, name: str, title: str, ylabel: str) -> None:
        """Write a labelled, noninteractive PNG figure."""
        path = self.root / "plots" / f"{name}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        fig, ax = plt.subplots(figsize=(16, 8))
        try:
            for column in data.columns:
                series = data[column]
                ax.plot(data.index, series.to_numpy(), label=str(column))
            ax.set_title(title)
            ax.set_ylabel(ylabel)
            ax.grid(alpha=0.2)
            ax.legend()
            fig.tight_layout()
            fig.savefig(path, dpi=150)
        finally:
            plt.close(fig)
        LOGGER.info("Saved %s", path)

def pnl_frame(curve: Curve) -> pd.DataFrame:
    """Extract and reconcile daily gross, cost and net currency PnL.

    Missing cost observations are interpreted as zero only where
    the resulting accounting identity reconciles.
    """
    frame = pd.concat(
        [curve.gross.as_ts, curve.costs.as_ts, curve.net.as_ts],
        axis=1,
    )
    frame.columns = list(PNL_KINDS)

    if frame.empty or not frame.index.is_unique:
        msg = "Empty PnL or duplicate dates"
        raise ValueError(msg)

    frame = frame.sort_index()

    if np.isinf(frame.to_numpy(dtype=float)).any():
        msg = "Infinite PnL observations"
        raise ValueError(msg)

    if frame[["gross", "net"]].isna().any().any():
        msg = "Missing gross or net PnL observations"
        raise ValueError(msg)

    frame["costs"] = frame["costs"].fillna(0.0)

    np.testing.assert_allclose(
        frame["gross"] + frame["costs"],
        frame["net"],
        rtol=1e-10,
        atol=1e-8,
    )

    return frame

def sharpe(series: pd.Series) -> float:
    """Calculate annualised zero-benchmark Sharpe from daily PnL."""
    volatility = float(series.std())
    if not np.isfinite(volatility) or volatility <= 0:
        return float("nan")
    return float(series.mean()) / volatility * BUSINESS_DAYS_PER_YEAR**0.5


def statistics(frame: pd.DataFrame, capital: float) -> dict[str, float]:
    """Calculate constant-notional performance statistics."""
    net = cast("pd.Series", frame["net"])
    gross = cast("pd.Series", frame["gross"])
    costs = cast("pd.Series", frame["costs"])
    scale = 100.0 / capital
    return {
        "gross_sharpe": sharpe(gross),
        "net_sharpe": sharpe(net),
        "annual_return_pct": float(net.mean()) * BUSINESS_DAYS_PER_YEAR * scale,
        "annual_volatility_pct": float(net.std()) * BUSINESS_DAYS_PER_YEAR**0.5 * scale,
        "annual_cost_drag_pct": -float(costs.mean()) * BUSINESS_DAYS_PER_YEAR * scale,
    }


def period_statistics(frame: pd.DataFrame, capital: float) -> pd.DataFrame:
    """Calculate full-history and trailing calendar-period statistics."""
    dates = pd.DatetimeIndex(frame.index)
    end = dates[-1]
    rows = {"full": statistics(frame, capital)}
    for years in (30, 25, 20, 15, 10, 5, 3, 1):
        start = end - pd.DateOffset(years=years)
        if start >= dates[0]:
            rows[f"{years}y"] = statistics(frame.loc[dates > start], capital)
    return pd.DataFrame.from_dict(rows, orient="index")


def rolling_sharpe(frame: pd.DataFrame) -> pd.DataFrame:
    """Calculate trailing net and gross SR using business-day windows."""
    results: dict[str, pd.Series] = {}
    for kind in ("gross", "net"):
        for years in (1, 3, 5, 10):
            window = years * BUSINESS_DAYS_PER_YEAR
            rolling = frame[kind].rolling(window)
            volatility = rolling.std()
            results[f"{kind}_{years}y"] = (
                rolling.mean() / volatility.where(volatility > 0)
                * np.sqrt(BUSINESS_DAYS_PER_YEAR)
            )
    return pd.DataFrame(results)


def export_portfolio(
    exporter: Exporter, group: CurveGroup, prefix: str, target_vol: float
) -> pd.DataFrame:
    """Export portfolio accounting, constituents, performance and plots."""
    # Preserve raw portfolio accounting even if subsequent validation fails.
    raw = pd.concat([group.gross.as_ts, group.costs.as_ts, group.net.as_ts], axis=1)
    raw.columns = list(PNL_KINDS)
    exporter.save(raw, f"{prefix}_portfolio_pnl_raw")
    frame = pnl_frame(group)
    exporter.save(frame, f"{prefix}_portfolio_pnl")
    periods = period_statistics(frame, exporter.capital)
    exporter.save(periods, f"{prefix}_period_statistics")
    LOGGER.info("%s performance:\n%s", prefix, periods.to_string())
    rolling = rolling_sharpe(frame)
    exporter.save(rolling, f"{prefix}_rolling_sharpe")
    for kind in ("gross", "net"):
        exporter.plot(
            rolling.filter(regex=f"^{kind}_"),
            f"{prefix}_rolling_{kind}_sharpe",
            f"{prefix}: rolling {kind} Sharpe",
            "Annualised Sharpe ratio",
        )
    pct = frame / exporter.capital * 100.0
    realised_vol = pct["net"].rolling(256).std() * BUSINESS_DAYS_PER_YEAR**0.5
    volatility = pd.DataFrame({"realised": realised_vol, "target": target_vol})
    exporter.save(volatility, f"{prefix}_rolling_volatility")
    exporter.plot(
        volatility, f"{prefix}_rolling_volatility",
        f"{prefix}: rolling annualised volatility", "%",
    )
    cumulative = pct.cumsum()
    exporter.plot(cumulative[["gross", "net"]], f"{prefix}_cumulative_pnl",
                  f"{prefix}: cumulative PnL", "% of notional capital")
    exporter.plot(cumulative[["costs"]], f"{prefix}_cumulative_costs",
                  f"{prefix}: cumulative costs", "% of notional capital")
    drawdown = cumulative[["net"]] - cumulative[["net"]].cummax().clip(lower=0)
    exporter.plot(drawdown, f"{prefix}_drawdown", f"{prefix}: drawdown",
                  "% of notional capital")
    matrices: dict[str, dict[str, pd.Series]] = {
        kind: {} for kind in PNL_KINDS
    }
    rows: dict[str, dict[str, float]] = {}
    for instrument, curve in group.dict_of_account_curves.items():
        try:
            individual = pnl_frame(curve)
        except (ValueError, AssertionError) as exc:
            msg = f"Invalid {prefix} accounting for {instrument}"
            raise ValueError(msg) from exc

        rows[instrument] = statistics(individual, exporter.capital)
        for kind in PNL_KINDS:
            matrices[kind][instrument] = individual[kind]
    for kind, values in matrices.items():
        matrix = pd.DataFrame(values)
        exporter.save(matrix, f"{prefix}_instrument_{kind}_pnl")
        total = matrix.sum(axis=1).reindex(frame.index, fill_value=0.0)
        np.testing.assert_allclose(total, frame[kind], rtol=1e-9, atol=1e-7)
    exporter.save(pd.DataFrame.from_dict(rows, orient="index"),
                  f"{prefix}_instrument_statistics")
    return frame


def export_positions(exporter: Exporter, system: TradingSystem,
                     instruments: Sequence[str]) -> None:
    """Export intermediate forecasts, holdings and allocation weights."""
    methods: dict[str, Callable[[str], pd.Series]] = {
        "combined_forecasts": system.combForecast.get_combined_forecast,
        "subsystem_positions": system.positionSize.get_subsystem_position,
        "notional_positions": system.portfolio.get_notional_position,
        "buffered_positions": system.accounts.get_buffered_position,
    }
    for name, method in methods.items():
        exporter.save(pd.DataFrame({code: method(code) for code in instruments}), name)
    exporter.save(system.portfolio.get_instrument_weights(), "instrument_weights")
    exporter.save(system.portfolio.get_instrument_diversification_multiplier(),
                  "instrument_diversification_multiplier")


def export_asset_classes(exporter: Exporter, prefix: str) -> None:
    """Aggregate instrument accounting using packaged reference data."""
    reference = pd.read_csv(REFERENCE_PATH).set_index("Instrument")
    for kind in PNL_KINDS:
        path = exporter.root / "data" / f"{prefix}_instrument_{kind}_pnl.csv"
        matrix = pd.read_csv(path, index_col=0, parse_dates=True)
        classes = reference.loc[matrix.columns, "AssetClass"]
        if classes.isna().any():
            msg = "Missing asset class in reference data"
            raise ValueError(msg)
        aggregate = matrix.T.groupby(classes).sum().T
        exporter.save(aggregate, f"{prefix}_asset_class_{kind}_pnl")
        if kind == "net":
            exporter.plot(aggregate.cumsum() / exporter.capital * 100.0,
                          f"{prefix}_asset_class_pnl", f"{prefix}: asset-class PnL",
                          "% of notional capital")


def export_signals(exporter: Exporter, accounts: Accounts,
                   instruments: Sequence[str]) -> None:
    """Export native weighted rule accounting, separately from portfolio PnL."""
    totals: dict[str, dict[str, pd.Series]] = {kind: {} for kind in PNL_KINDS}
    for number, instrument in enumerate(instruments, start=1):
        LOGGER.info("Signal accounting %d/%d: %s", number, len(instruments), instrument)
        group = accounts.pandl_for_instrument_rules(instrument)
        matrices: dict[str, dict[str, pd.Series]] = {kind: {} for kind in PNL_KINDS}
        for rule, curve in group.dict_of_account_curves.items():
            # Rule curves may have missing observations outside forecast coverage.
            for kind in PNL_KINDS:
                component = cast("Curve", getattr(curve, kind))
                series = component.as_ts
                if np.isinf(series.to_numpy(dtype=float)).any():
                    msg = f"Infinite rule PnL: {instrument}/{rule}/{kind}"
                    raise ValueError(msg)
                matrices[kind][rule] = series
                previous = totals[kind].get(rule)
                totals[kind][rule] = (
                    series.fillna(0.0) if previous is None
                    else previous.add(series, fill_value=0.0)
                )
        for kind, values in matrices.items():
            exporter.save(pd.DataFrame(values), f"signals/{instrument}_{kind}")
    for kind, values in totals.items():
        exporter.save(pd.DataFrame(values), f"signal_{kind}_pnl")
    exporter.plot(pd.DataFrame(totals["net"]).fillna(0.0).cumsum()
                  / exporter.capital * 100.0, "signal_pnl",
                  "Weighted forecast accounting (not exact attribution)",
                  "% of notional capital")


def parse_args(argv: Sequence[str] | None = None) -> Options:
    """Parse optional execution switches."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source",
        choices=("research", "production"),
        default="research",
    )
    parser.add_argument("--output", type=Path)
    parser.add_argument("--skip-optimised", action="store_true")
    parser.add_argument("--skip-signals", action="store_true")
    args = parser.parse_args(argv)
    default_dir = (
        "mxm_v01_operational"
        if args.source == "production"
        else "mxm_v01"
    )
    output = args.output or Path.home() / "backtests" / default_dir
    return Options(
        output=output,
        optimise=not args.skip_optimised,
        signals=not args.skip_signals,
        source=args.source,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Execute the requested stages, saving outputs before later calculations."""
    options = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")
    root = options.output / stamp
    root.mkdir(parents=True, exist_ok=False)
    copyfile(CONFIG_PATH, root / "config.yaml")
    LOGGER.info("Output directory: %s", root)
    with ExitStack() as stack:
        if options.source == "production":
            from sysdata.data_blob import dataBlob
            from sysproduction.data.sim_data import (
                get_sim_data_object_for_production,
            )

            data = stack.enter_context(
                dataBlob(log_name="MXM-Operational-Backtest")
            )
            sim_data = get_sim_data_object_for_production(data)
        else:
            sim_data = csvFuturesSimData()

        system = futures_system(sim_data=sim_data)

        (root / "source.txt").write_text(options.source + "\\n")

        return run_backtest(options, root, system)


def run_backtest(options: Options, root: Path, system) -> int:
    """Run accounting against the selected simulation data source."""
    instruments = system.get_instrument_list()
    expected = set(system.config.instrument_weights)

    if set(instruments) != expected:
        raise ValueError(
            f"Universe mismatch: "
            f"missing={sorted(expected - set(instruments))}; "
            f"unexpected={sorted(set(instruments) - expected)}"
        )

    if options.source == "production" and len(instruments) != 157:
        raise ValueError(
            f"Expected 157 operational instruments, got {len(instruments)}"
        )

    LOGGER.info(
        "Source: %s; instruments: %d",
        options.source, len(instruments),
    )
    capital = float(system.config.notional_trading_capital)
    if not np.isfinite(capital) or capital <= 0:
        msg = "Notional capital must be finite and positive"
        raise ValueError(msg)
    exporter = Exporter(root, capital, system.config.base_currency)
    LOGGER.info("Calculating standard portfolio")
    target_vol = float(system.config.percentage_vol_target)
    standard = export_portfolio(
        exporter, system.accounts.portfolio(), "standard", target_vol
    )
    export_asset_classes(exporter, "standard")
    export_positions(exporter, system, instruments)
    if options.optimise:
        LOGGER.info("Calculating optimised portfolio")
        optimised = export_portfolio(
            exporter, system.accounts.optimised_portfolio(), "optimised", target_vol
        )
        exporter.save(system.optimisedPositions.get_optimised_position_df(), "optimised_positions")
        export_asset_classes(exporter, "optimised")
        comparison = pd.concat([standard["net"], optimised["net"]], axis=1)
        comparison.columns = ["standard", "optimised"]
        exporter.plot(comparison.fillna(0.0).cumsum() / capital * 100.0,
                      "portfolio_comparison", "Standard and optimised net PnL",
                      "% of notional capital")
    if options.signals:
        export_signals(exporter, system.accounts, instruments)
    (root / "COMPLETE").touch()
    LOGGER.info("Backtest complete: %s", root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
