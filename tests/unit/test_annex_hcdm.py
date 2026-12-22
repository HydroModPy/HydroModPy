"""The HCDM inversion: lithology_conductivity against its closed form and the workbook.

The non-negative least square is `scipy.optimize.nnls`; it is checked here against the
bounded least square of `scipy.optimize.lsq_linear` (the same QP as the original
`quadprog.solve_qp` with a non-negative constraint) on the workbook of catchments, and
against an exact recovery on synthetic data.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from hydromodpy.errors import ConfigError
from hydromodpy_annex.hcdm import hcdm_figure, lithology_conductivity

WORKBOOK = Path(__file__).parents[2] / "hydromodpy_annex" / "data" / "watershed_lithology.xlsx"

LITHOLOGIES = [
    "Schistes du Brioverien",
    "Schistes et grès du Primaire",
    "Plutonique_paleozoique",
    "plutonique_proterozoique",
    "metamorphique_paleozoique",
    "metamorphique_proterozoique, paleozoique",
    "metamorphique_proterozoique",
]
NAMES = ["Schistes Briv", "Schistes Prim", "Plutonique Paleo", "Plutonic Protero", "Metamorphic"]


def workbook_matrices():
    """The shares of the five lithologies and the K_eq of the workbook, as arrays."""
    import pandas as pd

    table = pd.read_excel(WORKBOOK)
    raw = np.column_stack([table[name].values.astype(float) for name in LITHOLOGIES[:4]])
    meta = sum(table[name].values.astype(float) for name in LITHOLOGIES[4:])
    raw = np.column_stack([raw, meta])
    shares = raw / raw.sum(axis=1)[:, None]
    return table["Keq_new"].values.astype(float), shares


def test_exact_recovery() -> None:
    shares = np.array([[0.8, 0.2], [0.5, 0.5], [0.1, 0.9]])
    K_true = np.array([2.0e-6, 5.0e-7])
    K_eq = shares @ K_true
    table = lithology_conductivity(K_eq, shares, ["a", "b"])
    assert np.allclose(table["K"].values, K_true, rtol=1e-12)
    assert np.allclose(table["variance"].values, 0.0, atol=1e-30)
    assert np.allclose(table["sigma"].values, 0.0, atol=1e-15)
    assert np.allclose(table["low"].values, K_true, rtol=1e-9)
    assert np.allclose(table["high"].values, K_true, rtol=1e-9)
    assert list(table.index) == ["a", "b"]
    assert list(table.columns) == ["K", "variance", "mu", "sigma", "low", "high"]


def test_zero_conductivity_has_no_lognormal_law() -> None:
    # a lithology absent from every catchment gets K = 0 from the non-negative fit
    shares = np.array([[1.0, 0.0], [1.0, 0.0], [1.0, 0.0]])
    K_eq = shares @ np.array([2.0e-6, 9.0e-6])
    table = lithology_conductivity(K_eq, shares, ["present", "absent"])
    absent = table.loc["absent"]
    assert absent["K"] == 0.0
    assert np.isnan(absent["mu"]) and np.isnan(absent["sigma"])
    assert np.isnan(absent["low"]) and np.isnan(absent["high"])
    present = table.loc["present"]
    # the residuals are zero here, so the interval collapses on K
    assert np.isclose(present["low"], present["K"])
    assert np.isclose(present["high"], present["K"])


def test_workbook_against_the_closed_form() -> None:
    from scipy.optimize import lsq_linear

    K_eq, shares = workbook_matrices()
    table = lithology_conductivity(K_eq, shares, NAMES, level=0.90)
    K_qp = lsq_linear(shares, K_eq, bounds=(0.0, np.inf)).x
    residual = K_eq - shares @ K_qp
    var_qp = lsq_linear(shares**2, residual**2, bounds=(0.0, np.inf)).x
    assert np.allclose(table["K"].values, K_qp, rtol=1e-12)
    assert np.allclose(table["variance"].values, var_qp, rtol=1e-12)
    # the log-normal law: sigma^2 = ln(1 + var / K^2), the interval at the level
    from scipy.stats import norm

    sigma = np.sqrt(np.log1p(table["variance"].values / table["K"].values ** 2))
    assert np.allclose(table["sigma"].values, sigma, rtol=1e-12)
    mu = np.log(table["K"].values) - sigma**2 / 2.0
    assert np.allclose(table["mu"].values, mu, rtol=1e-12)
    assert np.allclose(table["low"].values, np.exp(mu + sigma * norm.ppf(0.05)), rtol=1e-12)
    assert np.allclose(table["high"].values, np.exp(mu + sigma * norm.ppf(0.95)), rtol=1e-12)
    assert (table["low"] < table["high"]).all()
    assert table.attrs["level"] == 0.90


def test_workbook_figure(scratch: Path) -> None:
    from matplotlib.figure import Figure

    K_eq, shares = workbook_matrices()
    table = lithology_conductivity(K_eq, shares, NAMES)
    figure = hcdm_figure(table)
    assert isinstance(figure, Figure)
    figure.savefig(scratch / "hcdm.png")


@pytest.mark.parametrize(
    ("K_eq", "shares", "names", "level"),
    [
        (np.array([1.0, 2.0]), np.ones((2, 2)), ["a", "b"], 0.9),  # rows do not sum to 1
        (np.array([-1.0, 2.0]), np.array([[0.5, 0.5], [0.5, 0.5]]), ["a", "b"], 0.9),
        (np.array([1.0, 2.0]), np.array([[0.5, 0.5], [0.5, 0.5]]), ["a", "b"], 1.5),
        (np.array([1.0, 2.0]), np.ones((2, 3)) / 3.0, ["a", "b"], 0.9),  # shape mismatch
        (np.array([1.0, 2.0]), np.array([[0.5, 0.5], [0.5, 0.5]]), ["a", "a"], 0.9),
    ],
)
def test_refusals(K_eq, shares, names, level) -> None:
    with pytest.raises(ConfigError) as raised:
        lithology_conductivity(K_eq, shares, names, level=level)
    assert raised.value.code == "E101"
