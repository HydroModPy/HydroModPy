"""Time steps inside a stress period, on each solver.

A stress period holds a constant forcing, and the end of the period is what is stored. The
number of steps in it is therefore the knob of the time error. The exact solution is the
response of a semi-infinite aquifer to a head step at its edge,

    h(x, t) = h_0 + dh erfc(x / (2 sqrt(D t))),    D = K b / Sy,

read at the end of one period, on a strip long enough for the far side to stay at rest. The
step is 1/100 of the thickness b, so the water table is close to linear.
"""

from __future__ import annotations

import dataclasses

import numpy as np
import pytest

from hydromodpy.errors import SolverError
from hydromodpy.model.boundaries import Drain
from hydromodpy.model.initial import HeadRule
from validation_cases.grid import Case, Variant, missing, solved
from validation_cases.measures import largest, rms
from validation_cases.meshes import boundary_sides, box_grid
from validation_cases.models import fixed_head, one_layer_model, stepped_time

CELL_M, LENGTH_M = 5.0, 200.0
K_M_S, SY = 1.0e-4, 0.1
HEAD_M, HEAD_STEP_M = 10.0, 0.1
PERIOD_S = 43200.0
MESH = {"modflow6": "regular", "modflow_nwt": "regular", "boussinesq": "triangle"}

pytestmark = [pytest.mark.analytical, pytest.mark.transient, pytest.mark.fast]


MODFLOW = pytest.mark.parametrize("solver", ["modflow6", "modflow_nwt"])


def play(solver: str, build, folder, **options):
    """Solve `build(h, mesh)` with the tight closures of the validation grid."""
    if lacking := missing(solver):
        pytest.skip(lacking)
    case = Case(
        id="time_steps",
        title="",
        source="",
        needs=frozenset(),
        h=CELL_M,
        primary="",
        build=build,
        compare=None,
        limits={},
        options={solver: options},
    )
    return solved(case, Variant(solver, solver, MESH[solver]), CELL_M, folder)


def error_of_a_head_step(solver: str, folder, *, nstp: int, tsmult: float = 1.0, **options):
    """The root mean square error [m] of the profile at the end of the period."""

    def build(h: float, mesh: str):
        grid = box_grid(mesh, LENGTH_M, h, h)
        sides = boundary_sides(grid)
        time = stepped_time(PERIOD_S, 1, nstp=nstp)
        return one_layer_model(
            grid,
            ground=2 * HEAD_M,
            bottom=0.0,
            K=K_M_S,
            Sy=SY,
            time=dataclasses.replace(time, tsmult=np.full(1, tsmult)),
            initial=HeadRule("custom", HEAD_M),
            boundaries=(
                fixed_head("west", sides["west"], HEAD_M + HEAD_STEP_M),
                fixed_head("east", sides["east"], HEAD_M),
            ),
        )

    from scipy.special import erfc

    played = play(solver, build, folder, **options)
    x = played.model.grid.centres[:, 0]
    west = x[boundary_sides(played.model.grid)["west"]].mean()
    reach = 2.0 * np.sqrt(K_M_S * HEAD_M / SY * PERIOD_S)
    exact = HEAD_M + HEAD_STEP_M * erfc(np.maximum(x - west, 0.0) / reach)
    return rms(played.heads[-1] - exact)


@pytest.mark.parametrize("solver", sorted(MESH))
def test_ten_steps_divide_the_error_of_one(solver: str, scratch) -> None:
    one, ten = (error_of_a_head_step(solver, scratch / str(n), nstp=n) for n in (1, 10))
    assert one > 9.0 * ten


@MODFLOW
def test_a_growth_factor_and_its_inverse_give_the_same_error(solver: str, scratch) -> None:
    """Equal steps are the best cut of a period, so the default growth factor is 1."""
    equal, growing, shrinking = (
        error_of_a_head_step(solver, scratch / str(r), nstp=10, tsmult=r) for r in (1.0, 2.0, 0.5)
    )
    assert equal < min(growing, shrinking)
    assert abs(growing - shrinking) < 1.0e-6


def test_adaptive_steps_keep_the_declared_ones(scratch) -> None:
    """No step fails here, so the adaptive scheme cuts nothing."""
    plain, adaptive = (
        error_of_a_head_step("modflow6", scratch / str(ats), nstp=10, ats=ats)
        for ats in (False, True)
    )
    assert adaptive == pytest.approx(plain, rel=1.0e-12)


def test_boussinesq_refuses_growing_steps(scratch) -> None:
    with pytest.raises(SolverError, match="equal steps") as refused:
        error_of_a_head_step("boussinesq", scratch, nstp=10, tsmult=1.2)
    assert refused.value.code == "E407"


@MODFLOW
def test_one_step_per_month_moves_the_monthly_discharge(solver: str, scratch) -> None:
    """A hillslope with a seasonal recharge, a river at its foot and seepage above it.

    Its response time is about 1.7 months, where one step per month is the furthest from the
    refined answer. A calibration on monthly discharges needs more than the default step.
    """
    rain_mm = np.array([90, 75, 60, 45, 25, 10, 5, 8, 30, 60, 85, 95], dtype=float)
    month_s = 30.0 * 86400.0

    def discharge(nstp: int) -> np.ndarray:
        def build(h: float, mesh: str):
            grid = box_grid(mesh, LENGTH_M, h, h)
            foot = boundary_sides(grid)["west"]
            slope = np.setdiff1d(np.arange(grid.n_cells), foot)
            return one_layer_model(
                grid,
                ground=30.0,
                bottom=0.0,
                K=3.0e-6,
                Sy=0.01,
                recharge=(rain_mm * 1.0e-3 / month_s)[:, None],
                time=stepped_time(month_s, rain_mm.size, nstp=nstp),
                initial=HeadRule("custom", 28.0),
                boundaries=(
                    fixed_head("west", foot, 28.0, rain_mm.size),
                    Drain(
                        layers=np.zeros(slope.size, dtype=np.int64),
                        cells=slope,
                        elevation=np.full(slope.size, 30.0),
                        conductance=1.0e-3 * np.asarray(grid.area)[slope],
                    ),
                ),
            )

        # a single precision NWT cannot close heads of 28 m below 1e-6 m where cells seep
        loose = {"headtol": 1.0e-6, "fluxtol": 1.0e-6} if solver == "modflow_nwt" else {}
        fields = play(solver, build, scratch / f"month_{nstp}", **loose).fields
        out = fields["budget_constant_head"] + fields["budget_drain"]
        return np.nansum(np.asarray(out, dtype=float), axis=(1, 2))

    one, thirty = discharge(1), discharge(30)
    assert largest(one / thirty - 1.0) > 0.10
