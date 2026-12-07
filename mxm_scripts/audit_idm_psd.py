"""Observational audit of PSD validity in the actual IDM domain."""

import argparse
from contextlib import ExitStack
from pathlib import Path
from datetime import datetime, timezone

import numpy as np
import pandas as pd

import matplotlib
matplotlib.use("Agg")
from matplotlib import pyplot as plt

from sysdata.data_blob import dataBlob
from sysdata.sim.csv_futures_sim_data import csvFuturesSimData
from sysproduction.data.sim_data import (
    get_sim_data_object_for_production,
)

from sysquant.optimisation.weights import portfolioWeights
from sysquant.estimators.diversification_multipliers import (
    diversification_mult_single_period,
)
from sysquant.estimators.psd import ensure_psd_correlation

from systems.provided.mxm_v01.run_system import futures_system


TOL = 1e-10


def matrix_diagnostics(matrix, prefix):
    n = len(matrix)

    result = {
        f"{prefix}_n": n,
        f"{prefix}_nonfinite": int(
            (~np.isfinite(matrix)).sum()
        ),
        f"{prefix}_lambda_min": np.nan,
        f"{prefix}_negative_eigenvalues": np.nan,
        f"{prefix}_status": "empty",
    }

    if n == 0:
        return result

    if not np.isfinite(matrix).all():
        result[f"{prefix}_status"] = "nonfinite"
        return result

    if not np.allclose(
        matrix, matrix.T, atol=TOL, rtol=0
    ):
        result[f"{prefix}_status"] = "asymmetric"
        return result

    if not np.allclose(
        np.diag(matrix), 1.0, atol=TOL, rtol=0
    ):
        result[f"{prefix}_status"] = "invalid_diagonal"
        return result

    eigenvalues = np.linalg.eigvalsh(
        (matrix + matrix.T) / 2
    )

    result.update({
        f"{prefix}_lambda_min": eigenvalues.min(),
        f"{prefix}_negative_eigenvalues": int(
            (eigenvalues < -TOL).sum()
        ),
        f"{prefix}_status": (
            "indefinite"
            if eigenvalues.min() < -TOL
            else "PSD"
        ),
    })

    return result


def idm_from_variance(variance, dm_max):
    # Reproduce native scalar fallback semantics.
    if not np.isfinite(variance) or variance < 0:
        return 1.0

    risk = np.sqrt(variance)

    if risk < 1e-7:
        return 1.0

    return min(1.0 / risk, dm_max)


def counterfactual_repair(matrix, weights, dm_max, context):
    result = {
        "variance": np.nan,
        "idm": np.nan,
        "rms_delta": np.nan,
        "max_delta": np.nan,
        "error": "",
    }

    try:
        repaired = ensure_psd_correlation(
            matrix.copy(),
            context=context,
        )

        variance = float(weights @ repaired @ weights)

        delta = repaired - matrix

        result.update({
            "variance": variance,
            "idm": idm_from_variance(variance, dm_max),
            "rms_delta": (
                np.sqrt(np.mean(delta**2))
                if delta.size else 0.0
            ),
            "max_delta": (
                np.max(np.abs(delta))
                if delta.size else 0.0
            ),
        })

    except Exception as exc:
        result["error"] = repr(exc)

    return result


def audit_period(corrmatrix, weights, dm_max):
    # Exactly reproduce native portfolio_stdev selection.
    valid_assets = list(
        set(weights.assets_with_data()).intersection(
            set(corrmatrix.assets_with_data())
        )
    )

    w = weights.subset(valid_assets).as_np()
    R = corrmatrix.subset(valid_assets).as_np()

    # Economic domain: exact nonzero weights.
    # No new tolerance, no weight renormalisation.
    active = w != 0.0

    wa = w[active]
    Ra = R[np.ix_(active, active)]

    q_native = float(w @ R @ w)
    q_active = float(wa @ Ra @ wa)

    native_idm = diversification_mult_single_period(
        corrmatrix,
        weights,
        dm_max=dm_max,
    )

    result = {
        "weight_sum": w.sum(),
        "active_weight_sum": wa.sum(),
        "zero_weight_assets": int((~active).sum()),
        "nonfinite_weights": int(
            (~np.isfinite(w)).sum()
        ),
        "native_variance": q_native,
        "active_variance": q_active,
        "variance_subset_delta": q_active - q_native,
        "idm_A_native": native_idm,
        "idm_A_reconstructed": idm_from_variance(
            q_native, dm_max
        ),
        "active_assets": ",".join(
            code
            for code, include in zip(valid_assets, active)
            if include
        ),
    }

    result.update(
        matrix_diagnostics(corrmatrix.as_np(), "stored")
    )

    result.update(
        matrix_diagnostics(R, "eligible")
    )

    result.update(
        matrix_diagnostics(Ra, "active")
    )

    # B: our previous implementation.
    # C: repair only the economically consumed submatrix.

    for variant, matrix, vector in [
        ("B", R, w),
        ("C", Ra, wa),
    ]:
        repair = counterfactual_repair(
            matrix,
            vector,
            dm_max,
            context=f"IDM audit variant {variant}",
        )

        result[f"idm_{variant}"] = repair["idm"]
        result[f"variance_{variant}"] = repair["variance"]
        result[f"rms_delta_{variant}"] = repair["rms_delta"]
        result[f"max_delta_{variant}"] = repair["max_delta"]
        result[f"error_{variant}"] = repair["error"]

    return result


def smooth_idm(values, index, ewma_span):
    daily = values.reindex(index, method="ffill")
    daily[daily.isna()] = 1.0

    return daily.ewm(span=ewma_span).mean()


def run(source, output):

    with ExitStack() as stack:

        if source == "production":
            data = stack.enter_context(
                dataBlob(log_name="MXM-IDM-PSD-Audit")
            )

            sim_data = get_sim_data_object_for_production(
                data
            )

        else:
            sim_data = csvFuturesSimData()

        system = futures_system(sim_data=sim_data)

        print("SOURCE:", source, flush=True)

        config = dict(
            system.config.instrument_div_mult_estimate
        )

        print("IDM CONFIG:", config, flush=True)

        dm_max = float(config.get("dm_max", 2.5))
        ewma_span = int(config.get("ewma_span", 125))

        correlations = (
            system.portfolio.get_instrument_correlation_matrix()
        )

        weights_df = (
            system.portfolio.get_instrument_weights()
        )

        native_daily_idm = (
            system.portfolio
            .get_instrument_diversification_multiplier()
        )

        if isinstance(native_daily_idm, pd.DataFrame):
            assert native_daily_idm.shape[1] == 1
            native_daily_idm = native_daily_idm.iloc[:, 0]

        # Native temporal and instrument alignment.
        weights_df = weights_df[
            correlations.column_names
        ]

        rows = []

        assert len(correlations.corr_list) == len(
            correlations.fit_dates
        )

        for corrmatrix, fit_period in zip(
            correlations.corr_list,
            correlations.fit_dates,
        ):
            date = fit_period.period_start

            weight_slice = weights_df[:date]

            if weight_slice.shape[0] == 0:
                rows.append({
                    "date": date,
                    "status": "no_weights",
                    "idm_A_native": 1.0,
                    "idm_A_reconstructed": 1.0,
                    "idm_B": 1.0,
                    "idm_C": 1.0,
                })

                continue

            weights = portfolioWeights(
                weight_slice.iloc[-1].to_dict()
            )

            result = audit_period(
                corrmatrix, weights, dm_max
            )

            result.update({
                "date": date,
                "weight_date": weight_slice.index[-1],
                "fit_start": fit_period.fit_start,
                "fit_end": fit_period.fit_end,
                "status": "tested",
            })

            rows.append(result)

        periods = (
            pd.DataFrame(rows)
            .set_index("date")
            .sort_index()
        )

        periods.to_csv(
            output / "fitting_period_diagnostics.csv"
        )

        tested = periods.loc[
            periods["status"] == "tested"
        ]

        # Verify the reconstructed scalar calculation.
        np.testing.assert_allclose(
            tested["idm_A_native"],
            tested["idm_A_reconstructed"],
            atol=1e-10,
            rtol=1e-10,
            equal_nan=True,
        )

        daily = pd.DataFrame(
            index=weights_df.index
        )

        for column in [
            "idm_A_native",
            "idm_B",
            "idm_C",
        ]:
            # Do not silently fill failed counterfactuals.
            if periods[column].isna().any():
                print(
                    f"Cannot reconstruct {column}: "
                    "counterfactual failures"
                )
                continue

            daily[column] = smooth_idm(
                periods[column],
                weights_df.index,
                ewma_span,
            )

        daily["native_system"] = (
            native_daily_idm.reindex(daily.index)
        )

        daily.to_csv(output / "daily_idm.csv")

        np.testing.assert_allclose(
            daily["idm_A_native"],
            daily["native_system"],
            atol=1e-10,
            rtol=1e-10,
            equal_nan=True,
        )

        print("\nNATIVE IDM RECONSTRUCTION: PASS")

    print("\n=== MATRIX VALIDITY ===")

    for domain in ["stored", "eligible", "active"]:
        print(f"\n{domain.upper()}")
        print(
            tested[f"{domain}_status"]
            .value_counts()
            .to_string()
        )

        print(
            tested[
                [
                    f"{domain}_n",
                    f"{domain}_lambda_min",
                    f"{domain}_negative_eigenvalues",
                ]
            ].describe().round(6).to_string()
        )

    print("\n=== FULL VS ACTIVE MATRIX VALIDITY ===")

    print(
        pd.crosstab(
            tested["eligible_status"],
            tested["active_status"],
        ).to_string()
    )

    print("\n=== NATIVE VARIANCE VALIDITY ===")
    print(
        "Negative variance:",
        (tested["native_variance"] < -TOL).sum(),
    )

    print(
        "Nonfinite variance:",
        (~np.isfinite(
            tested["native_variance"]
        )).sum(),
    )

    print(
        "Maximum full/active variance difference:",
        tested["variance_subset_delta"].abs().max(),
    )

    print("\n=== FITTING PERIOD COMPARISON ===")

    columns = [
        "eligible_n",
        "active_n",
        "eligible_lambda_min",
        "active_lambda_min",
        "native_variance",
        "idm_A_native",
        "idm_B",
        "idm_C",
        "rms_delta_B",
        "rms_delta_C",
    ]

    print(tested[columns].round(6).to_string())

    print("\n=== DAILY IDM COMPARISON ===")
    print(daily.describe().round(6).to_string())

    print("\n=== TERMINAL DAILY IDM ===")
    print(daily.tail().round(6).to_string())

    print("\n=== COUNTERFACTUAL FAILURES ===")

    for variant in ["B", "C"]:
        failures = tested.loc[
            tested[f"error_{variant}"] != "",
            f"error_{variant}",
        ]

        print(f"Variant {variant}: {len(failures)}")

        if len(failures):
            print(failures.to_string())

    # Visualisation.
    fig, ax = plt.subplots(figsize=(16, 6))

    for column, label in [
        ("idm_A_native", "A: Native"),
        ("idm_B", "B: Previous full-domain repair"),
        ("idm_C", "C: Local active-domain repair"),
    ]:
        if column in daily:
            ax.plot(
                daily.index,
                daily[column],
                label=label,
            )

    ax.set_title(f"IDM PSD comparison — {source}")
    ax.set_ylabel("Diversification multiplier")
    ax.legend()
    ax.grid(alpha=0.2)

    fig.tight_layout()
    fig.savefig(output / "idm_comparison.png", dpi=150)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(16, 6))

    for domain in ["stored", "eligible", "active"]:
        ax.plot(
            tested.index,
            tested[f"{domain}_lambda_min"],
            label=domain,
            marker=".",
        )

    ax.axhline(0, color="black", linewidth=0.8)
    ax.set_title(f"Minimum eigenvalues — {source}")
    ax.legend()
    ax.grid(alpha=0.2)

    fig.tight_layout()
    fig.savefig(output / "minimum_eigenvalues.png", dpi=150)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(16, 6))

    for domain in ["stored", "eligible", "active"]:
        ax.plot(
            tested.index,
            tested[f"{domain}_n"],
            label=domain,
        )

    ax.set_title(f"Instrument domains — {source}")
    ax.legend()
    ax.grid(alpha=0.2)

    fig.tight_layout()
    fig.savefig(output / "instrument_domains.png", dpi=150)
    plt.close(fig)

    (output / "COMPLETE").touch()

    print("\nOutput:", output)
    print("IDM AUDIT COMPLETE")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--source",
        choices=["research", "production"],
        required=True,
    )

    args = parser.parse_args()

    timestamp = datetime.now(timezone.utc).strftime(
        "%Y%m%d_%H%M%S"
    )

    output = (
        Path.home()
        / "backtests/mxm_v01_paper_candidate"
        / "analysis/idm_psd_audit"
        / args.source
        / timestamp
    )

    output.mkdir(parents=True, exist_ok=False)

    run(args.source, output)
