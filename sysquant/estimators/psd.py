"""Mathematical validation and repair of correlation matrices."""

import logging

import numpy as np
from statsmodels.stats.correlation_tools import corr_clipped


PSD_TOLERANCE = 1e-10
EIGENVALUE_FLOOR = 1e-10

logger = logging.getLogger(__name__)


def ensure_psd_correlation(
    matrix: np.ndarray,
    *,
    context: str = "correlation",
) -> np.ndarray:
    """
    Return a mathematically valid PSD correlation matrix.

    Preserve already valid matrices unchanged.

    Missing-data treatment and instrument selection must
    be performed by the caller before invoking this function.
    """

    matrix = np.asarray(matrix, dtype=float)

    if matrix.ndim != 2 or matrix.shape[0] != matrix.shape[1]:
        raise ValueError(f"{context}: matrix must be square")

    n = matrix.shape[0]

    if n == 0:
        return matrix

    if not np.isfinite(matrix).all():
        raise ValueError(f"{context}: non-finite correlations")

    symmetry_error = np.max(np.abs(matrix - matrix.T))

    if symmetry_error > PSD_TOLERANCE:
        raise ValueError(
            f"{context}: asymmetric correlation matrix, "
            f"error={symmetry_error:.6g}"
        )

    diagonal_error = np.max(np.abs(np.diag(matrix) - 1.0))

    if diagonal_error > PSD_TOLERANCE:
        raise ValueError(
            f"{context}: invalid correlation diagonal, "
            f"error={diagonal_error:.6g}"
        )

    symmetric = (matrix + matrix.T) / 2.0

    eigenvalues = np.linalg.eigvalsh(symmetric)
    lambda_min_before = float(eigenvalues[0])

    if lambda_min_before >= -PSD_TOLERANCE:
        return matrix

    repaired = corr_clipped(
        symmetric,
        threshold=EIGENVALUE_FLOOR,
    )

    if not np.isfinite(repaired).all():
        raise ValueError(f"{context}: non-finite repair result")

    repaired = (repaired + repaired.T) / 2.0

    np.fill_diagonal(repaired, 1.0)

    lambda_min_after = float(
        np.linalg.eigvalsh(repaired)[0]
    )

    if lambda_min_after < -PSD_TOLERANCE:
        raise ValueError(
            f"{context}: PSD repair failed, "
            f"lambda_min={lambda_min_after:.6g}"
        )

    delta = repaired - matrix

    logger.warning(
        "PSD repair: context=%s n=%d "
        "lambda_min_before=%.8g "
        "lambda_min_after=%.8g "
        "negative_eigenvalues=%d "
        "frobenius_delta=%.8g "
        "rms_delta=%.8g "
        "max_delta=%.8g",
        context,
        n,
        lambda_min_before,
        lambda_min_after,
        int(np.sum(eigenvalues < -PSD_TOLERANCE)),
        np.linalg.norm(delta, "fro"),
        np.sqrt(np.mean(delta**2)),
        np.max(np.abs(delta)),
    )

    return repaired
