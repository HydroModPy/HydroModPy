"""Advection and dispersion in a column against the exact flux-inlet solution, through the library.

Compared with: the resident concentration of a continuous flux inlet (third-type boundary,
Lapidus and Amundson 1952; van Genuchten and Alves 1982 solution A2) of the 1D
advection-dispersion equation. In HydroModPy the solute enters with the recharge, so the
inlet of the column is a flux: the recharge of the west cells carries the whole flow of the
column at the concentration c0, and a fixed head at the outlet closes the water balance.

The column is the one of the reference case: 50 m long, 0.1 m cells, pore velocity 0.1 m/day,
porosity 0.3, dispersion 0.01 m2/day, 200 steps in 100 days. The heads stay above the top of
the 10 m aquifer, so every cell is confined and v is uniform; the residual error of v is the
closure of the flow solve, read back from the heads. The runs go through the library: a
`Model` on a strip mesh, `solve` of the flow, `solve` of the transport beside it with
`upstream=(flow,)`, and `read` into a `MemoryStore`.

The error comes from the time step. The implicit step adds a dispersion v^2 dt / 2, a quarter
of D here, and dt/4 alone brings the error from 3.4 to 1.0 %. The published case of the same
column holds the concentration of the first cell (CNC package) and measures 2.2 % on quads,
2.5 % on Voronoi and 2.7 % on triangles. The flux inlet is a harder front for the same scheme:
a column written by hand with flopy, without HydroModPy, gives 2.5 % with the CNC inlet and
3.4 % with the flux inlet. This file measures 3.5 % / 2.9 % / 3.3 %, and 0.9 % on the refined
quads.
The same column also runs with MT3D-USGS behind MODFLOW-NWT on the quads.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from flow_helpers import assert_metric_above, assert_metric_below, require_binaries
from transport_helpers import (
    CELL_M,
    COLUMN_LENGTH_M,
    COLUMN_ROWS,
    RUN_DAYS,
    SECONDS_PER_DAY,
    TRANSPORT_STEPS,
    check_exact_solution,
    column_model,
    column_scores,
    flux_inlet_concentration,
    ogata_banks_concentration,
    read_results,
    run_flow,
)

from hydromodpy.call import Call
from hydromodpy.solvers import mf6_gwt, mt3dms, nwt, solve
from hydromodpy.time import lengths

# Bars: NSE above 0.999 on every grid, and a largest relative error at the probes under the
# limit of the grid. The reference numbers (fixed-concentration inlet) are 2.2 % quads,
# 2.5 % Voronoi, 2.7 % triangles; MODFLOW 6 itself does 1.4 times worse on a flux inlet (see
# above), so the limits are the measured 3.54 / 2.94 / 3.30 % rounded up.
NSE_MIN = 0.999
GRID_MAX_REL_ERROR = {"regular": 0.036, "voronoi": 0.030, "triangle": 0.034}
REFINED_NSE_MIN = 0.99
REFINED_MAX_REL_ERROR = 0.01  # measured 0.94 %
REFINED_ERROR_RATIO_MAX = 0.5  # dt/4 and dx/2 must divide the error by at least 2
MT3D_MAX_REL_ERROR = 0.001  # measured 0.037 % on the quads

# The exact formulas are checked before use: residual of dc/dt = d cxx - v cx by numerical
# derivatives, and the inlet condition (flux v c0 for the flux inlet, c = c0 for Ogata-Banks).
ADE_RESIDUAL_MAX = 1.0e-2
INLET_CONDITION_MAX = 1.0e-2

V_M_PER_S = 0.1 / SECONDS_PER_DAY
D_M2_PER_S = 0.01 / SECONDS_PER_DAY


def _run_gwt_column(engine: str, scratch: Path, h: float, nstp: int):
    """Run the column with GWT on a strip of ``engine`` and return (grid, store, times, heads)."""
    require_binaries("mf6")
    rows = COLUMN_ROWS[engine]
    model, grid, _west, _east = column_model(engine, 1, RUN_DAYS * SECONDS_PER_DAY, nstp, h=h)
    folder = scratch / f"gwt_{engine}_{h:g}_{nstp}"
    folder.mkdir(parents=True, exist_ok=True)
    call = Call.local(folder)
    flow = run_flow(model, call)
    sim = solve(
        model,
        "modflow6",
        mf6_gwt.Options(
            spc_name="NO3",
            sconc_init=0.0,
            sconc_input=1.0,
            porosity=0.3,
            disp_long=D_M2_PER_S / V_M_PER_S,
            scheme="TVD",
        ),
        call,
        upstream=(flow,),
    )
    store = read_results(flow, sim)
    times = np.asarray(flow.native["times"], dtype=float)
    heads = np.asarray(flow.native["heads"], dtype=float)
    return grid, store, times, heads, h


def _pore_velocity_from_heads(grid, heads) -> float:
    """The pore velocity (m/day) of the interior of the column, from the fitted head gradient."""
    centres = np.asarray(grid.centres)
    x = centres[:, 0]
    middle = (x > 5.0) & (x < COLUMN_LENGTH_M - 5.0)
    gradient = np.polyfit(x[middle], heads[-1][0, middle], 1)[0]
    k_m_per_s = 10.0 / SECONDS_PER_DAY
    return -gradient * k_m_per_s / 0.3 * SECONDS_PER_DAY


@pytest.mark.validation
@pytest.mark.analytical
@pytest.mark.transient
@pytest.mark.mf6
def test_the_exact_solutions_satisfy_the_equation_and_the_inlet():
    """Numerical-derivative check of the two closed forms before they are used as a reference."""
    flux_residual, flux_inlet = check_exact_solution(
        flux_inlet_concentration, V_M_PER_S, D_M2_PER_S, 1.0
    )
    ogata_residual, ogata_inlet = check_exact_solution(
        ogata_banks_concentration, V_M_PER_S, D_M2_PER_S, 1.0
    )
    assert_metric_below(
        "Relative ADE residual of the flux-inlet solution", flux_residual, ADE_RESIDUAL_MAX
    )
    assert_metric_below(
        "Relative inlet flux error of the flux-inlet solution", flux_inlet, INLET_CONDITION_MAX
    )
    assert_metric_below(
        "Relative ADE residual of the Ogata-Banks solution", ogata_residual, ADE_RESIDUAL_MAX
    )
    assert_metric_below(
        "Relative inlet concentration error of the Ogata-Banks solution",
        ogata_inlet,
        INLET_CONDITION_MAX,
    )


@pytest.mark.validation
@pytest.mark.analytical
@pytest.mark.transient
@pytest.mark.mf6
@pytest.mark.slow
@pytest.mark.parametrize("engine", ["regular", "triangle", "voronoi"])
def test_column_matches_the_flux_inlet_solution(engine: str, scratch: Path):
    """GWT on a strip mesh against the flux-inlet solution at the probe times."""
    grid, store, times, heads, h = _run_gwt_column(engine, scratch, CELL_M, TRANSPORT_STEPS)
    v = _pore_velocity_from_heads(grid, heads)
    assert_metric_below("Pore velocity of the column, m/day", abs(v - 0.1) / 0.1, 5.0e-3)
    nse, max_rel = column_scores(store, grid, h, times)
    assert_metric_above("Nash-Sutcliffe efficiency of the concentration", nse, NSE_MIN)
    assert_metric_below(
        f"Largest relative concentration error on {engine}", max_rel, GRID_MAX_REL_ERROR[engine]
    )


@pytest.mark.validation
@pytest.mark.analytical
@pytest.mark.transient
@pytest.mark.mf6
@pytest.mark.slow
def test_refinement_divides_the_error(scratch: Path):
    """Refining dt by 4 and dx by 2 on the quads must divide the error by at least 2."""
    grid, store, times, _heads, h = _run_gwt_column(
        "regular", scratch / "base", CELL_M, TRANSPORT_STEPS
    )
    base_nse, base_err = column_scores(store, grid, h, times)
    grid2, store2, times2, _heads2, h2 = _run_gwt_column(
        "regular", scratch / "refined", CELL_M / 2.0, 4 * TRANSPORT_STEPS
    )
    refined_nse, refined_err = column_scores(store2, grid2, h2, times2)
    assert_metric_above("Refined-grid Nash-Sutcliffe efficiency", refined_nse, REFINED_NSE_MIN)
    assert_metric_below("Refined-grid largest error", refined_err, REFINED_MAX_REL_ERROR)
    assert_metric_below(
        "Refined error over production error", refined_err / base_err, REFINED_ERROR_RATIO_MAX
    )


@pytest.mark.validation
@pytest.mark.analytical
@pytest.mark.transient
@pytest.mark.nwt
@pytest.mark.slow
def test_mt3dms_column_behind_modflow_nwt_matches_the_flux_inlet_solution(scratch: Path):
    """The same column with MT3D-USGS behind MODFLOW-NWT on the quads, saved at each period end."""
    require_binaries("mfnwt", "mt3dusgs")
    nper, perlen_s, nstp = 20, 5.0 * SECONDS_PER_DAY, 10  # dt = 0.5 day, saved every 5 days
    model, grid, _west, _east = column_model("regular", nper, perlen_s, nstp, steady=False)
    folder = scratch / "mt3d"
    folder.mkdir(parents=True, exist_ok=True)
    call = Call.local(folder)
    flow_options = mt3dms.flow_options(
        nwt.Options(
            name="col",
            runtime=nwt.Runtime(nwt=nwt.NwtOptions(headtol=1e-7, fluxtol=1e-9)),
        )
    )
    flow = solve(model, "modflow_nwt", flow_options, call)
    sim = solve(
        model,
        "mt3dms",
        mt3dms.Options(
            spc_name="NO3",
            sconc_init=0.0,
            sconc_input=1.0,
            porosity=0.3,
            disp_long=D_M2_PER_S / V_M_PER_S,
            scheme="TVD",
        ),
        call,
        upstream=(flow,),
    )
    store = read_results(flow, sim)
    times = np.cumsum(np.asarray(lengths(model.time), dtype=float))
    nse, max_rel = column_scores(store, grid, CELL_M, times)
    assert_metric_above(
        "Nash-Sutcliffe efficiency of the MT3D-USGS concentration", nse, REFINED_NSE_MIN
    )
    assert_metric_below(
        "Largest relative MT3D-USGS concentration error", max_rel, MT3D_MAX_REL_ERROR
    )
