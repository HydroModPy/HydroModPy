"""Twin cases of a calibration: a search must find the truth it was built with.

A twin builds its own observations from a known truth, one solve of a `Model` at the true
parameters or a closed form, adds noise when the case has some, and `calibrate` plays
`hydromodpy.calibration.search` on the cost. The test then reads the values found and
checks them against the truth within the tolerance of the case. `CASES` at the end of the
file is the table: one row per physical situation, Dupuit between fixed heads (the same on
a perturbed mesh, with noise on the flux, as a posterior), K by zones, a linearised
recharge step (with noise on the flux), a nonlinear reservoir, 1D groundwater, a Brutsaert
recession.

Units are SI (m, s, m/s, m3/s). A tolerance is the absolute error allowed on one parameter
in SI, or a distance in log10 for a parameter searched on a log scale (`log_tolerance`).
The tolerances are the ones the cases were given; they are never loosened.
"""

from __future__ import annotations

import math
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from hydromodpy.calibration import Parameter, Score, search
from hydromodpy.calibration.search import Result
from hydromodpy.call import Call
from hydromodpy.model import Model
from hydromodpy.model.initial import HeadRule
from hydromodpy.solvers import Request, solve
from hydromodpy.solvers.modflow6 import flow as mf6
from validation_cases.meshes import boundary_sides, box_grid
from validation_cases.models import fixed_head, one_layer_model, steady_time, stepped_time

MF6_RUNTIME = dict(
    complexity="moderate",
    outer_dvclose=1e-8,
    inner_dvclose=1e-9,
    inner_rclose=1e-9,
    outer_maximum=500,
    inner_maximum=500,
)
"""The runtime of the validation grid: BCGS with ILU, closures that do not stop early."""

STRIP_LX_M, STRIP_LY_M = 400.0, 50.0
"""The Dupuit strip of the twins, m."""

STRIP_TOP_M, STRIP_BOTTOM_M = 20.0, 0.0
"""Flat top and impermeable base of the strip, m."""

WEST_HEAD_M, EAST_HEAD_M, INIT_HEAD_M = 10.0, 5.0, 7.5
"""Heads held on the west and east faces and the initial head of the strip, m."""

RECHARGE_STEP_LX_M, RECHARGE_STEP_LY_M, RECHARGE_STEP_H_M = 100.0, 10.0, 2.0
"""The recharge-step strip and its cell size, m."""

RECHARGE_STEP_M_S = 10.0e-3 / 86400.0
"""The 10 mm/day recharge of the step, m/s."""

RECHARGE_STEP_PERIOD_S, RECHARGE_STEP_NPER = 43200.0, 60
"""Thirty days at twelve-hour steps, the time of the recharge-step case."""

ZONE_EDGES_M = (STRIP_LX_M / 3.0, 2.0 * STRIP_LX_M / 3.0)
"""The two abscissae that cut the strip into its three K zones, m."""

HEAD_CELLS = ((0, 2, 6), (0, 2, 20), (0, 2, 34))
"""The cells whose heads the piecewise twin reads, one per zone."""

MID_CELL = (0, 2, 20)
"""The middle cell of the 40-column strip, the head the perturbed twin reads."""


@dataclass(frozen=True)
class Built:
    """A built twin: its cost on the SI values, and what it must find."""

    cost: Callable[[Mapping[str, float]], float | Score]
    truth: Mapping[str, float]
    tolerance: Mapping[str, float] = field(default_factory=dict)  # absolute, SI
    log_tolerance: Mapping[str, float] = field(default_factory=dict)  # in log10


@dataclass(frozen=True)
class Twin:
    """One row of `CASES`: the truth, the search, and what a pass is."""

    name: str
    truth: Mapping[str, float]
    parameters: Mapping[str, Parameter]
    method: str
    max_trials: int
    build: Callable[[Path], Built]
    seed: int = 0
    options: Mapping[str, Any] = field(default_factory=dict)  # options of the method
    within: float = 1.0  # multiple of the tolerance the case allows
    posterior: bool = False  # the method gives a sample, which must hold the truth too


def _solve(model: Model, folder: Path) -> Any:
    """Solve one trial with MODFLOW 6 in its own folder of the scratch."""
    return solve(model, "modflow6", mf6.Options(**MF6_RUNTIME), Call.local(folder))


def _q_east(sim, model: Model) -> float:
    """The discharge that leaves the strip through the east fixed head, m3/s."""
    nrow, ncol = model.grid.shape
    asked = [
        Request(f"q{row}", "budget_constant_head", "cell", cell=(0, row, ncol - 1))
        for row in range(nrow)
    ]
    got = mf6.observe(sim, asked)
    return -float(sum(float(np.asarray(got[f"q{row}"]).ravel()[-1]) for row in range(nrow)))


def _head(sim, cell: tuple[int, int, int]) -> np.ndarray:
    """The head of one cell on every step of the run, m."""
    got = mf6.observe(sim, [Request("h", "head", "cell", cell=cell)])
    return np.asarray(got["h"], dtype=float).ravel()


def _strip_model(K, h_m: float, *, time, recharge=0.0, boundaries_nper: int = 1) -> Model:
    """The one-layer strip Model at cell size `h_m`, with fixed heads west and east."""
    grid = box_grid("regular", STRIP_LX_M, STRIP_LY_M, h_m)
    sides = boundary_sides(grid)
    boundaries = (
        fixed_head("west", sides["west"], WEST_HEAD_M, boundaries_nper),
        fixed_head("east", sides["east"], EAST_HEAD_M, boundaries_nper),
    )
    return one_layer_model(
        grid,
        ground=STRIP_TOP_M,
        bottom=STRIP_BOTTOM_M,
        K=K,
        time=time,
        recharge=recharge,
        initial=HeadRule("custom", INIT_HEAD_M),
        boundaries=boundaries,
    )


def _zoned_K(values: Mapping[str, float], centres: np.ndarray) -> np.ndarray:
    """The K of each cell from the three zone values, by the abscissa of its centre."""
    return np.where(
        centres[:, 0] < ZONE_EDGES_M[0],
        values["K_west"],
        np.where(centres[:, 0] < ZONE_EDGES_M[1], values["K_middle"], values["K_east"]),
    )


def build_dupuit(
    scratch: Path,
    *,
    h_truth_m: float = 10.0,
    h_search_m: float = 10.0,
    noise: float = 0.0,
    noise_seed: int = 21,
) -> Built:
    """The Dupuit twin: steady strip between fixed heads, the east discharge observed.

    With `h_truth_m` finer than `h_search_m` the truth is solved on a perturbed mesh and
    the search reads the middle head as well, so the two meshes are not compared cell for
    cell. `noise` is a relative noise on the observed discharge.
    """
    truth_model = _strip_model(1e-4, h_truth_m, time=steady_time())
    sim = _solve(truth_model, scratch / "truth")
    q_true = _q_east(sim, truth_model)
    h_true = _head(sim, MID_CELL) if h_truth_m != h_search_m else None
    rng = np.random.default_rng(noise_seed)
    q_observed = q_true * (1.0 + noise * rng.standard_normal())
    played = [0]

    def cost(values: Mapping[str, float]) -> float:
        played[0] += 1
        model = _strip_model(values["K"], h_search_m, time=steady_time())
        trial = _solve(model, scratch / f"trial-{played[0]}")
        q = _q_east(trial, model)
        out = abs(q / q_observed - 1.0)
        if h_true is not None:
            out += float(np.sqrt(np.mean((_head(trial, MID_CELL) - h_true) ** 2)))
        return out

    return Built(cost, {"K": 1e-4}, tolerance={"K": 2e-5})


def build_dupuit_posterior(scratch: Path) -> Built:
    """The Dupuit twin as a posterior: the same discharge, no noise, a chain as the answer."""
    truth_model = _strip_model(1e-4, 10.0, time=steady_time())
    q_true = _q_east(_solve(truth_model, scratch / "truth"), truth_model)
    played = [0]
    accuracy = 0.02  # relative accuracy of the discharge, the one the chain reads

    def cost(values: Mapping[str, float]) -> Score:
        played[0] += 1
        model = _strip_model(values["K"], 10.0, time=steady_time())
        q = _q_east(_solve(model, scratch / f"trial-{played[0]}"), model)
        miss = abs(q / q_true - 1.0)
        return Score(miss, log_likelihood=-0.5 * (miss / accuracy) ** 2)

    return Built(cost, {"K": 1e-4}, tolerance={"K": 2e-5})


def build_piecewise(scratch: Path) -> Built:
    """The Boussinesq twin with K by zones: three heads and the east discharge observed."""
    truth = {"K_west": 2e-4, "K_middle": 5e-5, "K_east": 1e-4}
    centres = np.asarray(box_grid("regular", STRIP_LX_M, STRIP_LY_M, 10.0).centres)
    truth_model = _strip_model(_zoned_K(truth, centres), 10.0, time=steady_time())
    sim = _solve(truth_model, scratch / "truth")
    q_true = _q_east(sim, truth_model)
    h_true = np.array([float(_head(sim, cell)[-1]) for cell in HEAD_CELLS])
    played = [0]

    def cost(values: Mapping[str, float]) -> float:
        played[0] += 1
        model = _strip_model(_zoned_K(values, centres), 10.0, time=steady_time())
        trial = _solve(model, scratch / f"trial-{played[0]}")
        heads = np.array([float(_head(trial, cell)[-1]) for cell in HEAD_CELLS])
        q = _q_east(trial, model)
        return float(np.sqrt(np.mean((heads - h_true) ** 2)) + abs(q / q_true - 1.0))

    return Built(
        cost,
        truth,
        tolerance={"K_west": 2.5e-5, "K_middle": 1.5e-5, "K_east": 1.5e-5},
    )


def build_recharge_step(
    scratch: Path, *, flux_only: bool = False, noise: float = 0.0, noise_seed: int = 31
) -> Built:
    """The linearised recharge-step twin: transient K and Sy on head and outlet discharge.

    The strip is 100 x 10 m, 20 m thick, heads held at 10 m, recharged at 10 mm/day for
    thirty days at twelve-hour steps. `flux_only` observes the outlet discharge alone,
    with a relative `noise` on it.
    """
    time = stepped_time(RECHARGE_STEP_PERIOD_S, RECHARGE_STEP_NPER, nstp=1)

    def model_of(K: float, Sy: float) -> Model:
        grid = box_grid("regular", RECHARGE_STEP_LX_M, RECHARGE_STEP_LY_M, RECHARGE_STEP_H_M)
        sides = boundary_sides(grid)
        boundaries = (
            fixed_head("west", sides["west"], 10.0, RECHARGE_STEP_NPER),
            fixed_head("east", sides["east"], 10.0, RECHARGE_STEP_NPER),
        )
        return one_layer_model(
            grid,
            ground=20.0,
            bottom=0.0,
            K=K,
            Sy=Sy,
            recharge=RECHARGE_STEP_M_S,
            time=time,
            initial=HeadRule("custom", 10.0),
            boundaries=boundaries,
        )

    truth_model = model_of(1e-4, 0.10)
    sim = _solve(truth_model, scratch / "truth")
    nrow, ncol = truth_model.grid.shape
    mid = (0, nrow // 2, ncol // 2)
    h_true = _head(sim, mid)
    q_true = np.array(
        [
            -float(
                np.asarray(
                    mf6.observe(
                        sim,
                        [Request(f"q{r}", "budget_constant_head", "cell", cell=(0, r, ncol - 1))],
                    )[f"q{r}"]
                ).ravel()[-1]
            )
            for r in range(nrow)
        ]
    ).sum()
    rng = np.random.default_rng(noise_seed)
    q_observed = q_true * (1.0 + noise * rng.standard_normal(q_true.size))
    played = [0]

    def cost(values: Mapping[str, float]) -> float:
        played[0] += 1
        model = model_of(values["K"], values["Sy"])
        trial = _solve(model, scratch / f"trial-{played[0]}")
        q = np.array(
            [
                -float(
                    np.asarray(
                        mf6.observe(
                            trial,
                            [
                                Request(
                                    f"q{r}", "budget_constant_head", "cell", cell=(0, r, ncol - 1)
                                )
                            ],
                        )[f"q{r}"]
                    ).ravel()[-1]
                )
                for r in range(nrow)
            ]
        ).sum()
        if flux_only:
            return float(np.sqrt(np.mean(((q - q_observed) / q_observed) ** 2)))
        return float(
            np.sqrt(np.mean((_head(trial, mid) - h_true) ** 2))
            + np.sqrt(np.mean(((q - q_observed) / q_observed) ** 2))
        )

    tolerance = {"K": 2e-5, "Sy": 0.05} if flux_only else {"K": 1.5e-5, "Sy": 0.04}
    return Built(cost, {"K": 1e-4, "Sy": 0.10}, tolerance=tolerance)


# -- closed forms -------------------------------------------------------------------------------


def _reservoir_inflow(n_days: int, seed: int = 3, amplitude: float = 0.03) -> np.ndarray:
    """Piecewise-constant daily inflow in m/day, a few pulses (the case of the reservoir)."""
    rng = np.random.default_rng(seed)
    inflow = np.zeros(n_days)
    starts = rng.integers(1, max(2, n_days - 6), size=max(3, n_days // 20))
    durations = rng.integers(2, 6, size=starts.size)
    for start, duration in zip(starts, durations):
        inflow[start : start + duration] += amplitude * (0.5 + rng.random())
    return inflow


def _reservoir_outflow(k: float, n: float, inflow: np.ndarray) -> np.ndarray:
    """The daily outlet of one nonlinear reservoir, d h/dt = Q_in - k h^n, forward Euler."""
    h = 0.0
    out = np.empty_like(inflow)
    for i, q_in in enumerate(inflow):
        released = k * max(h, 0.0) ** n
        h = max(h + float(q_in) - released, 0.0)
        out[i] = released
    return out


def build_reservoir(scratch: Path) -> Built:
    """The reservoir twin: Q_out = k h^n on a 90-day pulse train, Gaussian noise 5 % of the max."""
    inflow = _reservoir_inflow(90)
    truth = {"k": 0.25, "n": 1.5}
    clean = _reservoir_outflow(truth["k"], truth["n"], inflow)
    rng = np.random.default_rng(13)
    observed = np.maximum(clean + rng.normal(0.0, 0.05 * clean.max(), clean.size), 0.0)

    def cost(values: Mapping[str, float]) -> float:
        return float(
            np.sqrt(np.mean((_reservoir_outflow(values["k"], values["n"], inflow) - observed) ** 2))
        )

    return Built(cost, truth, tolerance={"n": 0.3}, log_tolerance={"k": 0.3})


def _groundwater_1d(
    T: float,
    S: float,
    *,
    L_m: float = 1000.0,
    nx: int = 41,
    t_end_s: float = 50.0 * 86400.0,
    nt: int = 51,
    recharge_m_s: float = 5.0e-9,
) -> np.ndarray:
    """Heads of the 1D confined aquifer S dh/dt = T d2h/dx2 + R, implicit, h = 0 at the ends.

    It starts at the steady state of the recharge and the recharge drops to zero at once,
    the classical recession. Returns the heads at the `nt` times, (nt, nx), m.
    """
    dx = L_m / (nx - 1)
    times = np.linspace(0.0, t_end_s, nt)
    dt = times[1] - times[0]
    inner = slice(1, nx - 1)
    laplacian = (
        np.diag(-2.0 * np.ones(nx - 2)) + np.diag(np.ones(nx - 3), 1) + np.diag(np.ones(nx - 3), -1)
    )
    steady = np.zeros(nx)
    steady[inner] = np.linalg.solve(laplacian, -recharge_m_s * dx * dx / T * np.ones(nx - 2))
    alpha = T * dt / (S * dx * dx)
    implicit = (
        np.diag((1.0 + 2.0 * alpha) * np.ones(nx - 2))
        + np.diag(-alpha * np.ones(nx - 3), 1)
        + np.diag(-alpha * np.ones(nx - 3), -1)
    )
    heads = np.zeros((nt, nx))  # the two ends stay at zero
    heads[0] = steady
    for k in range(1, nt):
        rhs = heads[k - 1][inner].copy()
        rhs[0] += alpha * heads[k - 1][0]
        rhs[-1] += alpha * heads[k - 1][-1]
        heads[k, inner] = np.linalg.solve(implicit, rhs)
    return heads


def build_groundwater_1d(scratch: Path) -> Built:
    """The 1D groundwater twin: T and S from one noisy head series at the middle well."""
    truth = {"T": 5.0e-3, "S": 1.0e-3}
    well = 20  # the node at x = 500 m of the 41
    clean = _groundwater_1d(truth["T"], truth["S"])[:, well]
    rng = np.random.default_rng(7)
    observed = clean + rng.normal(0.0, 5.0e-4, clean.size)

    def cost(values: Mapping[str, float]) -> float:
        return float(
            np.sqrt(np.mean((_groundwater_1d(values["T"], values["S"])[:, well] - observed) ** 2))
        )

    return Built(cost, truth, log_tolerance={"T": 0.3, "S": 0.5})


def brutsaert_flow(a: float, b: float, q0: float, times: np.ndarray) -> np.ndarray:
    """Q(t) of the Brutsaert-Nieber recession dQ/dt = -a Q^b, integrated, m3/s."""
    if abs(b - 1.0) < 1e-6:
        return q0 * np.exp(-a * times)
    exponent = 1.0 - b
    inside = np.clip(q0**exponent - a * exponent * times, 1.0e-30, None)
    return inside ** (1.0 / exponent)


def build_brutsaert(scratch: Path, *, noise_sigma: float = 0.05, noise_seed: int = 11) -> Built:
    """The Brutsaert recession twin: Q(t) of 60 days from Q0 = 5, lognormal noise."""
    truth = {"a": 0.08, "b": 1.2}
    times = np.arange(60, dtype=float)
    clean = brutsaert_flow(truth["a"], truth["b"], 5.0, times)
    rng = np.random.default_rng(noise_seed)
    observed = clean * np.exp(rng.normal(0.0, noise_sigma, times.size))

    def cost(values: Mapping[str, float]) -> float:
        return float(
            np.sqrt(np.mean((brutsaert_flow(values["a"], values["b"], 5.0, times) - observed) ** 2))
        )

    return Built(cost, truth, tolerance={"b": 0.25}, log_tolerance={"a": 0.2})


# -- the table and the play ---------------------------------------------------------------------


CASES = {
    "dupuit": Twin(
        name="dupuit",
        truth={"K": 1e-4},
        parameters={"K": Parameter(5e-5, 3e-4, scale="log")},
        method="scipy_nelder_mead",
        max_trials=30,
        options={"xatol": 1e-8, "fatol": 1e-8},
        seed=7,
        build=build_dupuit,
    ),
    "dupuit_perturbed": Twin(
        name="dupuit_perturbed",
        truth={"K": 1e-4},
        parameters={"K": Parameter(5e-5, 3e-4, scale="log")},
        method="grid",
        max_trials=11,
        seed=7,
        build=lambda scratch: build_dupuit(scratch, h_truth_m=5.0, h_search_m=10.0),
    ),
    "dupuit_noisy": Twin(
        name="dupuit_noisy",
        truth={"K": 1e-4},
        parameters={"K": Parameter(5e-5, 3e-4, scale="log")},
        method="scipy_nelder_mead",
        max_trials=30,
        options={"xatol": 1e-8, "fatol": 1e-8},
        seed=7,
        build=lambda scratch: build_dupuit(scratch, noise=0.01, noise_seed=21),
    ),
    "dupuit_posterior": Twin(
        name="dupuit_posterior",
        truth={"K": 1e-4},
        parameters={"K": Parameter(5e-5, 3e-4, scale="log")},
        method="da_mh_gp",
        max_trials=40,
        options={"chain_length": 30, "burn_in": 5, "n_init": 8, "retrain_every": 4},
        seed=7,
        build=build_dupuit_posterior,
        posterior=True,
    ),
    "piecewise_k": Twin(
        name="piecewise_k",
        truth={"K_west": 2e-4, "K_middle": 5e-5, "K_east": 1e-4},
        parameters={
            "K_west": Parameter(7.5e-5, 3.5e-4, scale="log"),
            "K_middle": Parameter(1.5e-5, 1.2e-4, scale="log"),
            "K_east": Parameter(3.5e-5, 1.75e-4, scale="log"),
        },
        method="scipy_nelder_mead",
        max_trials=42,
        options={"xatol": 1e-8, "fatol": 1e-8},
        seed=17,
        build=build_piecewise,
    ),
    "recharge_step": Twin(
        name="recharge_step",
        truth={"K": 1e-4, "Sy": 0.10},
        parameters={"K": Parameter(5e-5, 3e-4, scale="log"), "Sy": Parameter(0.04, 0.18)},
        method="scipy_nelder_mead",
        max_trials=12,
        options={"xatol": 1e-6, "fatol": 1e-6},
        seed=13,
        build=build_recharge_step,
    ),
    "recharge_step_noisy_flux": Twin(
        name="recharge_step_noisy_flux",
        truth={"K": 1e-4, "Sy": 0.10},
        parameters={"K": Parameter(5e-5, 3e-4, scale="log"), "Sy": Parameter(0.04, 0.18)},
        method="scipy_nelder_mead",
        max_trials=16,
        options={"xatol": 1e-6, "fatol": 1e-6},
        seed=31,
        build=lambda scratch: build_recharge_step(
            scratch, flux_only=True, noise=0.05, noise_seed=31
        ),
        within=8.0,  # the flux alone carries little of Sy: the case allows eight times its tolerance
    ),
    "reservoir": Twin(
        name="reservoir",
        truth={"k": 0.25, "n": 1.5},
        parameters={"k": Parameter(1e-2, 5.0, scale="log"), "n": Parameter(0.8, 2.5)},
        method="scipy_nelder_mead",
        max_trials=120,
        seed=13,
        build=build_reservoir,
    ),
    "groundwater_1d": Twin(
        name="groundwater_1d",
        truth={"T": 5.0e-3, "S": 1.0e-3},
        parameters={
            "T": Parameter(1e-4, 1e-1, scale="log"),
            "S": Parameter(1e-5, 1e-1, scale="log"),
        },
        method="scipy_nelder_mead",
        max_trials=60,
        seed=7,
        build=build_groundwater_1d,
    ),
    "brutsaert": Twin(
        name="brutsaert",
        truth={"a": 0.08, "b": 1.2},
        parameters={"a": Parameter(1e-3, 1.0, scale="log"), "b": Parameter(0.5, 2.5)},
        method="scipy_nelder_mead",
        max_trials=100,
        seed=11,
        build=build_brutsaert,
    ),
}
"""The twin cases, one row per physical situation."""


def calibrate(
    twin: Twin, scratch: Path, *, seed: int | None = None, max_trials: int | None = None
) -> Result:
    """Build the twin in `scratch` and play its search on its cost."""
    built = twin.build(scratch)
    return search(
        built.cost,
        twin.parameters,
        method=twin.method,
        max_trials=max_trials or twin.max_trials,
        seed=twin.seed if seed is None else seed,
        **twin.options,
    )


def errors_of(result: Result, built: Built, twin: Twin) -> dict[str, float]:
    """The error of the answer on each parameter: absolute in SI, and in log10."""
    out = {}
    for name, truth in twin.truth.items():
        found = result.values[name]
        out[name] = abs(found - truth)
        out[f"log10 {name}"] = abs(math.log10(found / truth))
    return out


def check(result: Result, built: Built, twin: Twin) -> dict[str, float]:
    """Assert the answer is within the tolerance of the case on every parameter.

    Returns the errors, absolute and in log10, so the test can print them.
    """
    errors = errors_of(result, built, twin)
    for name, allowed in built.tolerance.items():
        assert errors[name] <= twin.within * allowed, (
            f"{twin.name}: {name} = {result.values[name]:.6g}, truth {twin.truth[name]:.6g}, "
            f"error {errors[name]:.3g} > {twin.within * allowed:.3g}"
        )
    for name, allowed in built.log_tolerance.items():
        assert errors[f"log10 {name}"] <= twin.within * allowed, (
            f"{twin.name}: log10 {name} error {errors[f'log10 {name}']:.3g} > {twin.within * allowed:.3g}"
        )
    return errors


# -- the families of the v2 calibration cases ------------------------------------------------------
#
# The cases of the v2 `validation_cases/calibration/` that `CASES` above does not already prove.
# A recession alone identifies sqrt(K)/Sy and not K and Sy apart, so the hillslope twins search
# one of the two and hold the other at its truth. The two-well chronicle of the interface case
# identifies Kam, Syam and xi, so those three are the ones its twin searches.

DAY_S = 86400.0
"""One day, s."""

HILLSLOPE_Q0_M3_S = 0.35
"""The discharge at the virtual origin of the hillslope chronicle, m3/s."""

HILLSLOPE_K_M_S = 2.0e-4
"""The conductivity of the hillslope truth, m/s."""

HILLSLOPE_SY = 0.28
"""The specific yield of the hillslope truth, -."""

HILLSLOPE_AREA_M2 = 1.2e6
"""The area of the hillslope, m2; its length is L = 1.4 sqrt(A)."""

HILLSLOPE_AG = 0.7
"""The share of the area that drains to the outlet, -."""

HILLSLOPE_C = 4.8038
"""The constant of the law dQ/dt = -a Q^(3/2) of Brutsaert and Nieber (1977), both banks."""

HILLSLOPE_N_POINTS = 24
"""The points of the hillslope chronicle."""


def _hillslope_rate(k_m_s: float, sy: float) -> float:
    """The `a` of dQ/dt = -a Q^(3/2) of a hillslope aquifer, from its conductivity and Sy."""
    length_m = 1.4 * math.sqrt(HILLSLOPE_AREA_M2)
    return (
        HILLSLOPE_C * math.sqrt(k_m_s) * length_m / (sy * (HILLSLOPE_AG * HILLSLOPE_AREA_M2) ** 1.5)
    )


def _hillslope_times_s() -> np.ndarray:
    """The chronicle times, 24 points log-spaced from 0.1 day to five characteristic times, s."""
    rate = _hillslope_rate(HILLSLOPE_K_M_S, HILLSLOPE_SY)
    characteristic_s = 2.0 / (rate * math.sqrt(HILLSLOPE_Q0_M3_S))
    t_max_days = 5.0 * characteristic_s / DAY_S
    return np.logspace(math.log10(0.1), math.log10(t_max_days), HILLSLOPE_N_POINTS) * DAY_S


def _hillslope_clean() -> np.ndarray:
    """The noiseless discharge of the hillslope truth along the chronicle, m3/s."""
    return brutsaert_flow(
        _hillslope_rate(HILLSLOPE_K_M_S, HILLSLOPE_SY), 1.5, HILLSLOPE_Q0_M3_S, _hillslope_times_s()
    )


def build_hillslope(
    scratch: Path, *, free: str = "K", noise: float = 0.0, noise_seed: int = 123
) -> Built:
    """The hillslope-aquifer twin: K or Sy of the recession chronicle through the closed form.

    `free` names the parameter the search runs on, the other stays at its truth. `noise` is a
    relative Gaussian noise on the discharge.
    """
    clean = _hillslope_clean()
    times = _hillslope_times_s()
    rng = np.random.default_rng(noise_seed)
    observed = clean + rng.normal(0.0, noise * clean, clean.size)

    def cost(values: Mapping[str, float]) -> float:
        k = values["K"] if free == "K" else HILLSLOPE_K_M_S
        sy = values["Sy"] if free == "Sy" else HILLSLOPE_SY
        q = brutsaert_flow(_hillslope_rate(k, sy), 1.5, HILLSLOPE_Q0_M3_S, times)
        return float(np.sqrt(np.mean((q - observed) ** 2)))

    if free == "K":
        return Built(cost, {"K": HILLSLOPE_K_M_S}, tolerance={"K": 0.05 * HILLSLOPE_K_M_S})
    return Built(cost, {"Sy": HILLSLOPE_SY}, log_tolerance={"Sy": 0.3})


def build_hillslope_posterior(scratch: Path, *, noise_seed: int = 123) -> Built:
    """The hillslope twin as a posterior: the 8 % noisy chronicle, K searched, a chain answers."""
    clean = _hillslope_clean()
    times = _hillslope_times_s()
    rng = np.random.default_rng(noise_seed)
    observed = clean + rng.normal(0.0, 0.08 * clean, clean.size)
    accuracy = 0.08 * float(
        np.mean(clean)
    )  # the accuracy of the chronicle, the one the chain reads

    def cost(values: Mapping[str, float]) -> Score:
        q = brutsaert_flow(
            _hillslope_rate(values["K"], HILLSLOPE_SY), 1.5, HILLSLOPE_Q0_M3_S, times
        )
        rmse = float(np.sqrt(np.mean((q - observed) ** 2)))
        return Score(rmse, log_likelihood=-0.5 * float(np.sum(((q - observed) / accuracy) ** 2)))

    return Built(cost, {"K": HILLSLOPE_K_M_S}, tolerance={"K": 0.05 * HILLSLOPE_K_M_S})


def _two_reservoirs_outflow(k1: float, k2: float, inflow: np.ndarray) -> np.ndarray:
    """The daily outlet of two nonlinear reservoirs in series, Q_out = k h^n, forward Euler."""
    n = 1.5  # the exponent of both outlets, fixed as in the v2 case
    h1 = 0.0
    h2 = 0.0
    out = np.empty_like(inflow)
    for i, q_in in enumerate(inflow):
        released1 = k1 * max(h1, 0.0) ** n
        released2 = k2 * max(h2, 0.0) ** n
        h1 = max(h1 + float(q_in) - released1, 0.0)
        h2 = max(h2 + released1 - released2, 0.0)
        out[i] = released2
    return out


def build_two_reservoirs(scratch: Path) -> Built:
    """The two-reservoir twin: k1 and k2 of two reservoirs in series on the 90-day pulse train."""
    inflow = _reservoir_inflow(90)
    truth = {"k1": 0.4, "k2": 0.2}
    clean = _two_reservoirs_outflow(truth["k1"], truth["k2"], inflow)
    rng = np.random.default_rng(13)
    observed = np.maximum(clean + rng.normal(0.0, 0.05 * clean.max(), clean.size), 0.0)

    def cost(values: Mapping[str, float]) -> float:
        q = _two_reservoirs_outflow(values["k1"], values["k2"], inflow)
        return float(np.sqrt(np.mean((q - observed) ** 2)))

    return Built(cost, truth, log_tolerance={"k1": 0.3, "k2": 0.3})


INTERFACE_L_M, INTERFACE_H_M = 500.0, 12.0
"""The length of the 1D aquifer and the mean thickness of the linearisation, m."""

INTERFACE_TRUTH = {"Kam": 5.0, "Kav": 1.2, "Syam": 0.18, "Syav": 0.10, "xi": 220.0}
"""The truth of the interface twin: the K and Sy of the two materials (m/day, -) and xi, m."""

INTERFACE_NX, INTERFACE_DAYS = 21, 40
"""The nodes of the 1D grid and the days of the chronicle."""

INTERFACE_WET_MONTHS = (10, 11, 12, 1, 2, 3)
"""The wet months of the hydrological step recharge."""

INTERFACE_WET_M_DAY, INTERFACE_DRY_M_DAY = 0.003, 0.0004
"""The wet and dry recharge of the step, m/day."""

INTERFACE_HEAD_M = 6.0
"""The head held at x = 0 and the initial head, m."""


def _interface_recharge(n_steps: int) -> np.ndarray:
    """The daily recharge of the hydrological step, m/day; day 0 is the 1st of October 2000."""
    months = (9 + np.arange(n_steps)) % 12 + 1
    return np.where(np.isin(months, INTERFACE_WET_MONTHS), INTERFACE_WET_M_DAY, INTERFACE_DRY_M_DAY)


def _interface_heads(kam: float, kav: float, syam: float, syav: float, xi: float) -> np.ndarray:
    """The heads of the linearised 1D aquifer with two materials split at `xi`, (days, nodes), m.

    Sy dh/dt = d/dx(K H dh/dx) + R, one implicit Euler step per day, the head held at x = 0 and
    no flow at x = L, harmonic means of K H on the faces. K in m/day, time in days.
    """
    x = np.linspace(0.0, INTERFACE_L_M, INTERFACE_NX)
    dx = x[1] - x[0]
    k_nodes = np.where(x < xi, kam, kav)
    sy_nodes = np.where(x < xi, syam, syav)
    t_nodes = k_nodes * INTERFACE_H_M
    face_t = 2.0 * t_nodes[:-1] * t_nodes[1:] / (t_nodes[:-1] + t_nodes[1:])
    recharge = _interface_recharge(INTERFACE_DAYS + 1)
    n = INTERFACE_NX - 1  # the unknowns: the nodes 1..NX-1, node 0 holds the head, NX-1 no flow
    left = face_t / dx**2
    right = np.zeros(n)
    right[:-1] = face_t[1:] / dx**2
    storage = sy_nodes[1:]  # one day per step
    matrix = np.diag(storage + left + right) + np.diag(-right[:-1], 1) + np.diag(-left[1:], -1)
    heads = np.empty((INTERFACE_DAYS + 1, INTERFACE_NX))
    heads[0, :] = INTERFACE_HEAD_M
    for step in range(INTERFACE_DAYS):
        rhs = storage * heads[step, 1:] + recharge[step + 1]
        rhs[0] += left[0] * INTERFACE_HEAD_M
        heads[step + 1, 0] = INTERFACE_HEAD_M
        heads[step + 1, 1:] = np.maximum(np.linalg.solve(matrix, rhs), 1.0e-6)
    return heads


def build_interface_1d(scratch: Path, *, noise: float = 0.01, noise_seed: int = 123) -> Built:
    """The interface twin: Kam, Syam and xi from the head chronicle of the two wells, m.

    The wells sit mid upstream and mid downstream of the interface and are read every three
    days of forty, with a Gaussian `noise` in m. The cost reads Kav and Syav at their truth
    when they are not searched.
    """
    x = np.linspace(0.0, INTERFACE_L_M, INTERFACE_NX)
    wells = (
        int(np.argmin(np.abs(x - 0.5 * INTERFACE_TRUTH["xi"]))),
        int(np.argmin(np.abs(x - 0.5 * (INTERFACE_L_M + INTERFACE_TRUTH["xi"])))),
    )
    times = list(range(0, INTERFACE_DAYS + 1, 3))
    if times[-1] != INTERFACE_DAYS:
        times.append(INTERFACE_DAYS)
    clean = _interface_heads(
        INTERFACE_TRUTH["Kam"],
        INTERFACE_TRUTH["Kav"],
        INTERFACE_TRUTH["Syam"],
        INTERFACE_TRUTH["Syav"],
        INTERFACE_TRUTH["xi"],
    )[np.ix_(times, wells)]
    rng = np.random.default_rng(noise_seed)
    observed = clean + rng.normal(0.0, noise, clean.shape)

    def cost(values: Mapping[str, float]) -> float:
        heads = _interface_heads(
            values.get("Kam", INTERFACE_TRUTH["Kam"]),
            values.get("Kav", INTERFACE_TRUTH["Kav"]),
            values.get("Syam", INTERFACE_TRUTH["Syam"]),
            values.get("Syav", INTERFACE_TRUTH["Syav"]),
            values.get("xi", INTERFACE_TRUTH["xi"]),
        )
        return float(np.sqrt(np.mean((heads[np.ix_(times, wells)] - observed) ** 2)))

    return Built(
        cost,
        {
            "Kam": INTERFACE_TRUTH["Kam"],
            "Syam": INTERFACE_TRUTH["Syam"],
            "xi": INTERFACE_TRUTH["xi"],
        },
        # xi is a position read from a noisy chronicle: its band is one cell of the grid
        tolerance={
            "Kam": 0.05 * INTERFACE_TRUTH["Kam"],
            "xi": INTERFACE_L_M / (INTERFACE_NX - 1),
        },
        log_tolerance={"Syam": 0.3},
    )


FAMILIES = {
    "hillslope_k": Twin(
        name="hillslope_k",
        truth={"K": HILLSLOPE_K_M_S},
        parameters={"K": Parameter(1e-5, 1e-3, scale="log")},
        method="scipy_nelder_mead",
        max_trials=120,
        options={"xatol": 1e-10, "fatol": 1e-12},
        seed=7,
        build=lambda scratch: build_hillslope(scratch, free="K"),
    ),
    "hillslope_sy": Twin(
        name="hillslope_sy",
        truth={"Sy": HILLSLOPE_SY},
        parameters={"Sy": Parameter(0.20, 0.35)},
        method="scipy_nelder_mead",
        max_trials=120,
        options={"xatol": 1e-10, "fatol": 1e-12},
        seed=7,
        build=lambda scratch: build_hillslope(scratch, free="Sy"),
    ),
    "hillslope_noisy": Twin(
        name="hillslope_noisy",
        truth={"K": HILLSLOPE_K_M_S},
        parameters={"K": Parameter(1e-5, 1e-3, scale="log")},
        method="scipy_nelder_mead",
        max_trials=120,
        options={"xatol": 1e-10, "fatol": 1e-12},
        seed=7,
        build=lambda scratch: build_hillslope(scratch, free="K", noise=0.08, noise_seed=123),
        within=3.0,  # 8 % noise on 24 points: the case allows three times the row 19 band
    ),
    "hillslope_posterior": Twin(
        name="hillslope_posterior",
        truth={"K": HILLSLOPE_K_M_S},
        parameters={"K": Parameter(1e-5, 1e-3, scale="log")},
        method="da_mh_gp",
        max_trials=60,
        options={"chain_length": 40, "burn_in": 10, "n_init": 8, "retrain_every": 4},
        seed=7,
        build=build_hillslope_posterior,
        posterior=True,
        within=3.0,
    ),
    "two_reservoirs": Twin(
        name="two_reservoirs",
        truth={"k1": 0.4, "k2": 0.2},
        parameters={
            "k1": Parameter(1e-2, 5.0, scale="log"),
            "k2": Parameter(1e-2, 5.0, scale="log"),
        },
        method="scipy_de",
        max_trials=100,
        seed=13,
        build=build_two_reservoirs,
    ),
    "interface_1d": Twin(
        name="interface_1d",
        truth={
            "Kam": INTERFACE_TRUTH["Kam"],
            "Syam": INTERFACE_TRUTH["Syam"],
            "xi": INTERFACE_TRUTH["xi"],
        },
        parameters={
            "Kam": Parameter(1.0, 12.0),
            "Syam": Parameter(0.05, 0.4),
            "xi": Parameter(120.0, 380.0),
        },
        method="scipy_nelder_mead",
        max_trials=300,
        options={"xatol": 1e-10, "fatol": 1e-12},
        seed=7,
        build=lambda scratch: build_interface_1d(scratch, noise=0.01, noise_seed=123),
    ),
}
"""The twin families of the v2 cases, one row per case that `CASES` does not already prove."""
