"""The HCDM inversion: split the equivalent conductivity of catchments between their lithologies.

Method script by E. Baioni. Each catchment i has an equivalent conductivity
K_eq[i] (m/s) and a share A[i, j] of each lithology j, with the shares of a catchment
summing to 1, and the equivalent conductivity is the area-weighted sum

    K_eq = A @ K,   K >= 0,

solved as a non-negative least square (`scipy.optimize.nnls`, scale free, so no
scaling factors are needed). The squared residuals of that fit are then split the
same way between the lithologies,

    (K_eq - A @ K)^2 = A^2 @ var,   var >= 0,

and each lithology j gets a log-normal law of conductivity with mean K[j] and
variance var[j]: sigma^2 = ln(1 + var / K^2), mu = ln K - sigma^2 / 2, and the
interval of the level `level` is [exp(mu + sigma * z_a), exp(mu + sigma * z_{1-a})]
with z the quantiles of the standard normal and a = (1 - level) / 2. A lithology
whose K is zero has no log-normal law: its mu, sigma and interval are NaN.
"""

from __future__ import annotations

from typing import Any

import numpy as np

from hydromodpy.errors import ConfigError

SHARE_TOLERANCE = 1.0e-6
"""How far from 1 the shares of a catchment may sum before the call is refused."""


def lithology_conductivity(K_eq: Any, shares: Any, names: list[str], level: float = 0.90) -> Any:
    """The conductivity law of each lithology, one row per lithology.

    `K_eq` is the equivalent conductivity of each catchment (m/s, shape (n,)),
    `shares` the share of each lithology in each catchment (shape (n, m), each row
    summing to 1) and `names` the m lithology names. `level` is the level of the
    returned interval, 0.90 by default.

    Returns a DataFrame indexed by `names` with the columns `K` (m/s), `variance`
    (m2/s2), `mu` and `sigma` of the log-normal law in natural log, and `low` and
    `high` (m/s) the bounds of the interval at `level`. A lithology of K zero has
    no log-normal law: its `mu`, `sigma`, `low` and `high` are NaN.
    """
    import pandas as pd
    from scipy.optimize import nnls
    from scipy.stats import norm

    K_eq = np.asarray(K_eq, dtype=np.float64)
    A = np.asarray(shares, dtype=np.float64)
    if K_eq.ndim != 1 or K_eq.size == 0:
        raise ConfigError(f"K_eq is a 1-D array of catchments, got shape {K_eq.shape}", code="E101")
    if A.ndim != 2 or A.shape[0] != K_eq.size or A.shape[1] != len(names):
        raise ConfigError(
            f"shares is (n catchments, m lithologies) = ({K_eq.size}, {len(names)}), "
            f"got shape {A.shape}",
            code="E101",
        )
    if len(set(names)) != len(names):
        raise ConfigError("the lithology names hold a duplicate", code="E101")
    if not np.all(np.isfinite(K_eq)) or np.any(K_eq <= 0.0):
        raise ConfigError("K_eq holds a value that is not above 0 m/s", code="E101")
    if not np.all(np.isfinite(A)) or np.any(A < 0.0):
        raise ConfigError("shares holds a negative share", code="E101")
    row_sums = A.sum(axis=1)
    if np.any(np.abs(row_sums - 1.0) > SHARE_TOLERANCE):
        bad = int(np.argmax(np.abs(row_sums - 1.0)))
        raise ConfigError(
            f"the shares of catchment {bad} sum to {row_sums[bad]:.6f}, not 1. Give shares, "
            "not raw areas",
            code="E101",
        )
    if not 0.0 < level < 1.0:
        raise ConfigError(f"level is {level}, use a value strictly between 0 and 1", code="E101")

    K = nnls(A, K_eq)[0]
    residual = K_eq - A @ K
    variance = nnls(A**2, residual**2)[0]

    with np.errstate(divide="ignore", invalid="ignore"):
        sigma = np.sqrt(np.log1p(variance / K**2))
        mu = np.log(K) - sigma**2 / 2.0
    tail = (1.0 - level) / 2.0
    low = np.exp(mu + sigma * norm.ppf(tail))
    high = np.exp(mu + sigma * norm.ppf(1.0 - tail))
    # a lithology of K zero has no log-normal law
    zero = K <= 0.0
    mu[zero], sigma[zero], low[zero], high[zero] = np.nan, np.nan, np.nan, np.nan

    table = pd.DataFrame(
        {"K": K, "variance": variance, "mu": mu, "sigma": sigma, "low": low, "high": high},
        index=pd.Index(names, name="lithology"),
    )
    table.attrs["level"] = float(level)
    return table


def hcdm_figure(table: Any) -> Any:
    """The interval of each lithology of an `lithology_conductivity` table: log10 K
    on the y axis, one column per lithology, a vertical line from `low` to `high` and
    a marker at `K`. A lithology of K zero has no line. Returns the
    `matplotlib.figure.Figure`, no pyplot state."""
    from matplotlib.figure import Figure

    fig = Figure(figsize=(8.0, 5.0))
    ax = fig.add_subplot(111)
    for position, (name, row) in enumerate(table.iterrows(), start=1):
        if np.isnan(row["K"]) or row["K"] <= 0.0:
            continue
        ax.plot(
            [position, position],
            [np.log10(row["low"]), np.log10(row["high"])],
            color="k",
            linewidth=1.0,
        )
        ax.scatter(
            [position],
            [np.log10(row["K"])],
            marker="s",
            s=80,
            edgecolor="#8E142F",
            facecolor="#E63F49",
        )
    ax.set_xticks(range(1, len(table) + 1))
    ax.set_xticklabels(list(table.index), rotation=30, ha="right")
    ax.set_ylabel("log10 K (m/s)")
    ax.set_title(
        f"Log-normal interval at {100.0 * table.attrs.get('level', 0.90):.0f} % per lithology"
    )
    fig.tight_layout()
    return fig
