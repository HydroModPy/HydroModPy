"""Theis (1935) transient confined pumping benchmark against MODFLOW 6 and MODFLOW-NWT.

Compared with: the Theis (1935) drawdown of a confined aquifer, `s = Q / (4 pi T) W(u)`.

A fully penetrating well pumps at a constant rate ``Q`` in a homogeneous
isotropic confined aquifer of transmissivity ``T`` and storativity ``S``. The
numerical reference is an MF6 IMS-backed confined GWF model on a telescoping
grid; the NWT leg checks the NWT binary against the same closed form. The
DISV legs run the same aquifer on a disc of jittered concentric rings of
triangles (XT3D on by the target rule) or Voronoi polygons.

Tolerances are the v2 numbers: NSE above 0.999 and max pointwise relative error
below 1 % (tests/TOLERANCES.md rows 4 and 5), except the Voronoi disc which
keeps its own gap of row 138. Each MF6 workspace is also compared bit for bit
with its oracle snapshot (case ``val_theis``).

Scope: the model is built directly on the flopy SDK, so this test validates
MODFLOW against the Theis solution, not the hydromodpy pipeline.
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest
from flow_helpers import (
    THEIS_MAX_REL_ERROR,
    THEIS_NSE_MIN,
    THEIS_VORONOI_LIMITS,
    DisvMesh,
    assert_metric_above,
    assert_metric_below,
    compare_workspace_to_oracle,
    radial_mesh,
    require_binaries,
    solver_binary,
)
from scipy.special import exp1

PUMPING_RATE_M3_PER_DAY = 100.0
TRANSMISSIVITY_M2_PER_DAY = 100.0
STORATIVITY = 1.0e-4
AQUIFER_THICKNESS_M = 10.0
HYDRAULIC_CONDUCTIVITY_M_PER_DAY = TRANSMISSIVITY_M2_PER_DAY / AQUIFER_THICKNESS_M
SPECIFIC_STORAGE = STORATIVITY / AQUIFER_THICKNESS_M

# Telescoping grid: 1 m cells inside a 21-cell-wide fine patch, then geometric
# growth at 1.2 outward. With 40 growth cells per side the domain half-width
# reaches ~8.8 km, beyond the radius of influence at t = 10 d.
MIN_CELL_SIZE_M = 1.0
GROWTH_RATIO = 1.2
N_UNIFORM_SIDE = 10
N_GROWTH_SIDE = 40

OBSERVATION_RADII_M = (10.0, 50.0, 100.0)
OBSERVATION_TIMES_D = (1.0, 3.0, 10.0)

INITIAL_HEAD_M = 50.0

DISV_KIND = {"modflow6_irregular_tri": "triangle", "modflow6_voronoi": "voronoi"}
DISV_R_MAX_M = 9000.0
DISV_R_FINE_M = 1.0
DISV_GROWTH = 1.2
DISV_JITTER = 0.4
DISV_LIMITS: dict[str, tuple[float, float]] = {"modflow6_voronoi": THEIS_VORONOI_LIMITS}

N_STRESS_PERIODS = 10
PERIOD_LENGTH_D = 1.0
NSTP_PER_PERIOD = 20


def _build_telescoping_axis() -> np.ndarray:
    """Return ``delr`` / ``delc`` array symmetric about a central cell."""
    side: list[float] = [MIN_CELL_SIZE_M] * N_UNIFORM_SIDE
    current = MIN_CELL_SIZE_M
    for _ in range(N_GROWTH_SIDE):
        current *= GROWTH_RATIO
        side.append(current)
    return np.asarray(list(reversed(side)) + [MIN_CELL_SIZE_M] + side, dtype=float)


def _cell_centers(delta: np.ndarray) -> np.ndarray:
    """Return cell-center coordinates for an axis with cell widths ``delta``."""
    edges = np.concatenate(([0.0], np.cumsum(delta)))
    return 0.5 * (edges[:-1] + edges[1:])


def _theis_drawdown(radius_m: float, elapsed_d: float) -> float:
    """Return the analytical Theis drawdown ``s = Q / (4 pi T) * W(u)``."""
    u = (radius_m * radius_m * STORATIVITY) / (4.0 * TRANSMISSIVITY_M2_PER_DAY * elapsed_d)
    return float(PUMPING_RATE_M3_PER_DAY / (4.0 * math.pi * TRANSMISSIVITY_M2_PER_DAY) * exp1(u))


def _build_and_run_theis_model(workspace: Path) -> tuple[list[float], list[float]]:
    """Run the rectilinear MF6 confined Theis model and return numerical/analytical drawdowns."""
    import flopy  # local import - heavy dependency

    delr = _build_telescoping_axis()
    delc = delr.copy()
    n_cells = int(delr.size)
    centre_index = n_cells // 2
    x_centers = _cell_centers(delr)
    y_centers = _cell_centers(delc)
    well_x = x_centers[centre_index]
    well_y = y_centers[centre_index]

    sim = flopy.mf6.MFSimulation(
        sim_name="theis",
        sim_ws=str(workspace),
        exe_name=str(solver_binary("mf6")),
        version="mf6",
    )

    tdis_perioddata = [(PERIOD_LENGTH_D, NSTP_PER_PERIOD, 1.2) for _ in range(N_STRESS_PERIODS)]
    flopy.mf6.ModflowTdis(
        sim,
        time_units="DAYS",
        nper=N_STRESS_PERIODS,
        perioddata=tdis_perioddata,
    )
    flopy.mf6.ModflowIms(
        sim,
        print_option="SUMMARY",
        complexity="SIMPLE",
        outer_dvclose=1e-6,
        inner_dvclose=1e-8,
        linear_acceleration="CG",
    )

    gwf = flopy.mf6.ModflowGwf(sim, modelname="theis", save_flows=True)
    flopy.mf6.ModflowGwfdis(
        gwf,
        nlay=1,
        nrow=n_cells,
        ncol=n_cells,
        delr=delr,
        delc=delc,
        top=INITIAL_HEAD_M,
        botm=INITIAL_HEAD_M - AQUIFER_THICKNESS_M,
        length_units="METERS",
    )
    flopy.mf6.ModflowGwfic(gwf, strt=INITIAL_HEAD_M)
    flopy.mf6.ModflowGwfnpf(
        gwf,
        icelltype=0,  # confined
        k=HYDRAULIC_CONDUCTIVITY_M_PER_DAY,
    )
    flopy.mf6.ModflowGwfsto(
        gwf,
        iconvert=0,
        ss=SPECIFIC_STORAGE,
        sy=0.0,
        steady_state={0: False},
        transient={0: True},
    )

    well_record = [((0, centre_index, centre_index), -PUMPING_RATE_M3_PER_DAY)]
    wel_spd = {period: well_record for period in range(N_STRESS_PERIODS)}
    flopy.mf6.ModflowGwfwel(gwf, stress_period_data=wel_spd)

    chd_cells: list[tuple[tuple[int, int, int], float]] = []
    for col in range(n_cells):
        chd_cells.append(((0, 0, col), INITIAL_HEAD_M))
        chd_cells.append(((0, n_cells - 1, col), INITIAL_HEAD_M))
    for row in range(1, n_cells - 1):
        chd_cells.append(((0, row, 0), INITIAL_HEAD_M))
        chd_cells.append(((0, row, n_cells - 1), INITIAL_HEAD_M))
    flopy.mf6.ModflowGwfchd(gwf, stress_period_data={0: chd_cells})

    flopy.mf6.ModflowGwfoc(
        gwf,
        head_filerecord=f"{gwf.name}.hds",
        saverecord=[("HEAD", "ALL")],
    )

    sim.write_simulation(silent=True)
    success, _buff = sim.run_simulation(silent=True)
    assert success, "MF6 Theis simulation did not converge"

    head_file = flopy.utils.HeadFile(workspace / f"{gwf.name}.hds")
    totim_array = np.asarray(head_file.get_times())

    numerical: list[float] = []
    analytical: list[float] = []
    for radius in OBSERVATION_RADII_M:
        target_x = well_x + radius
        obs_j = int(np.argmin(np.abs(x_centers - target_x)))
        obs_i = centre_index
        discrete_radius = math.sqrt(
            (x_centers[obs_j] - well_x) ** 2 + (y_centers[obs_i] - well_y) ** 2
        )
        for requested_time in OBSERVATION_TIMES_D:
            time_idx = int(np.argmin(np.abs(totim_array - requested_time)))
            head_snapshot = head_file.get_data(totim=totim_array[time_idx])
            head_value = float(head_snapshot[0, obs_i, obs_j])
            numerical_drawdown = INITIAL_HEAD_M - head_value
            analytical_drawdown = _theis_drawdown(
                radius_m=discrete_radius,
                elapsed_d=float(totim_array[time_idx]),
            )
            numerical.append(numerical_drawdown)
            analytical.append(analytical_drawdown)

    return numerical, analytical


def _build_and_run_theis_model_nwt(workspace: Path) -> tuple[list[float], list[float]]:
    """Run the MODFLOW-NWT confined Theis model on the same telescoping grid.

    NWT holds the outer ring with ``ibound = -1`` and keeps the layer confined
    (``laytyp = 0``). The closure is tightened far below the NWT default
    (``headtol = 1e-2`` m would hide the 1 % bound on drawdowns of a few cm).
    """
    import flopy

    delr = _build_telescoping_axis()
    n_cells = int(delr.size)
    centre_index = n_cells // 2
    x_centers = _cell_centers(delr)
    well_x = x_centers[centre_index]

    model = flopy.modflow.Modflow(
        "theis",
        model_ws=str(workspace),
        exe_name=str(solver_binary("mfnwt")),
        version="mfnwt",
    )
    flopy.modflow.ModflowDis(
        model,
        nlay=1,
        nrow=n_cells,
        ncol=n_cells,
        delr=delr,
        delc=delr,
        top=INITIAL_HEAD_M,
        botm=INITIAL_HEAD_M - AQUIFER_THICKNESS_M,
        nper=N_STRESS_PERIODS,
        perlen=[PERIOD_LENGTH_D] * N_STRESS_PERIODS,
        nstp=[NSTP_PER_PERIOD] * N_STRESS_PERIODS,
        tsmult=[1.2] * N_STRESS_PERIODS,
        steady=[False] * N_STRESS_PERIODS,
        itmuni=4,
        lenuni=2,
    )
    ibound = np.ones((1, n_cells, n_cells), dtype=int)
    ibound[0, 0, :] = ibound[0, -1, :] = ibound[0, :, 0] = ibound[0, :, -1] = -1
    flopy.modflow.ModflowBas(model, ibound=ibound, strt=INITIAL_HEAD_M)
    flopy.modflow.ModflowUpw(
        model,
        laytyp=0,
        hk=HYDRAULIC_CONDUCTIVITY_M_PER_DAY,
        vka=HYDRAULIC_CONDUCTIVITY_M_PER_DAY,
        ss=SPECIFIC_STORAGE,
        sy=0.0,
    )
    flopy.modflow.ModflowWel(
        model,
        stress_period_data={
            period: [[0, centre_index, centre_index, -PUMPING_RATE_M3_PER_DAY]]
            for period in range(N_STRESS_PERIODS)
        },
    )
    flopy.modflow.ModflowNwt(model, headtol=1e-8, fluxtol=1e-6, maxiterout=200, linmeth=2)
    flopy.modflow.ModflowOc(
        model,
        stress_period_data={
            (period, NSTP_PER_PERIOD - 1): ["save head"] for period in range(N_STRESS_PERIODS)
        },
    )
    model.write_input()
    success, _buff = model.run_model(silent=True)
    assert success, "MODFLOW-NWT Theis simulation did not converge"

    head_file = flopy.utils.HeadFile(workspace / "theis.hds")
    totim_array = np.asarray(head_file.get_times())

    numerical: list[float] = []
    analytical: list[float] = []
    for radius in OBSERVATION_RADII_M:
        obs_j = int(np.argmin(np.abs(x_centers - (well_x + radius))))
        discrete_radius = float(abs(x_centers[obs_j] - well_x))
        for requested_time in OBSERVATION_TIMES_D:
            time_idx = int(np.argmin(np.abs(totim_array - requested_time)))
            head_snapshot = head_file.get_data(totim=totim_array[time_idx])
            numerical.append(INITIAL_HEAD_M - float(head_snapshot[0, centre_index, obs_j]))
            analytical.append(
                _theis_drawdown(radius_m=discrete_radius, elapsed_d=float(totim_array[time_idx]))
            )

    return numerical, analytical


def _build_and_run_theis_model_disv(
    workspace: Path, solver: str, force_xt3d: bool | None = None
) -> tuple[list[float], list[float], DisvMesh]:
    """Run the MF6 confined Theis model on a radial triangle or Voronoi DISV mesh."""
    import flopy

    mesh = radial_mesh(
        DISV_KIND[solver],
        r_max=DISV_R_MAX_M,
        r_fine=DISV_R_FINE_M,
        growth=DISV_GROWTH,
        jitter=DISV_JITTER,
        top=INITIAL_HEAD_M,
        botm=[INITIAL_HEAD_M - AQUIFER_THICKNESS_M],
    )
    use_xt3d = mesh.xt3d if force_xt3d is None else force_xt3d
    well_cell = mesh.cell_containing(0.0, 0.0)
    well_x, well_y = mesh.centers[well_cell]

    sim = flopy.mf6.MFSimulation(
        sim_name="theis",
        sim_ws=str(workspace),
        exe_name=str(solver_binary("mf6")),
        version="mf6",
    )
    flopy.mf6.ModflowTdis(
        sim,
        time_units="DAYS",
        nper=N_STRESS_PERIODS,
        perioddata=[(PERIOD_LENGTH_D, NSTP_PER_PERIOD, 1.2)] * N_STRESS_PERIODS,
    )
    # The target promotes SIMPLE to COMPLEX under XT3D (mf6.ims_complexity).
    flopy.mf6.ModflowIms(
        sim,
        print_option="SUMMARY",
        complexity="COMPLEX" if use_xt3d else "SIMPLE",
        outer_dvclose=1e-6,
        inner_dvclose=1e-8,
        linear_acceleration="BICGSTAB" if use_xt3d else "CG",
    )
    gwf = flopy.mf6.ModflowGwf(sim, modelname="theis", save_flows=True)
    flopy.mf6.ModflowGwfdisv(gwf, length_units="METERS", **mesh.disv_kwargs())
    flopy.mf6.ModflowGwfic(gwf, strt=INITIAL_HEAD_M)
    flopy.mf6.ModflowGwfnpf(
        gwf,
        icelltype=0,
        k=HYDRAULIC_CONDUCTIVITY_M_PER_DAY,
        xt3doptions=["XT3D"] if use_xt3d else None,
    )
    flopy.mf6.ModflowGwfsto(
        gwf,
        iconvert=0,
        ss=SPECIFIC_STORAGE,
        sy=0.0,
        steady_state={0: False},
        transient={0: True},
    )
    well_record = [((0, well_cell), -PUMPING_RATE_M3_PER_DAY)]
    flopy.mf6.ModflowGwfwel(
        gwf, stress_period_data={period: well_record for period in range(N_STRESS_PERIODS)}
    )
    chd = [((0, int(ic)), INITIAL_HEAD_M) for ic in mesh.boundary_cells]
    flopy.mf6.ModflowGwfchd(gwf, stress_period_data={0: chd})
    flopy.mf6.ModflowGwfoc(gwf, head_filerecord=f"{gwf.name}.hds", saverecord=[("HEAD", "ALL")])

    sim.write_simulation(silent=True)
    success, _buff = sim.run_simulation(silent=True)
    assert success, "MF6 Theis simulation on a DISV mesh did not converge"

    head_file = flopy.utils.HeadFile(workspace / f"{gwf.name}.hds")
    totim_array = np.asarray(head_file.get_times())

    numerical: list[float] = []
    analytical: list[float] = []
    for radius in OBSERVATION_RADII_M:
        obs = mesh.nearest_cell(well_x + radius, well_y)
        discrete_radius = float(
            np.hypot(mesh.centers[obs, 0] - well_x, mesh.centers[obs, 1] - well_y)
        )
        for requested_time in OBSERVATION_TIMES_D:
            time_idx = int(np.argmin(np.abs(totim_array - requested_time)))
            head_snapshot = head_file.get_data(totim=totim_array[time_idx])
            numerical.append(INITIAL_HEAD_M - float(head_snapshot[0, 0, obs]))
            analytical.append(
                _theis_drawdown(radius_m=discrete_radius, elapsed_d=float(totim_array[time_idx]))
            )

    return numerical, analytical, mesh


@pytest.mark.validation
@pytest.mark.analytical
@pytest.mark.transient
@pytest.mark.solver_sanity
@pytest.mark.parametrize(
    "solver",
    [
        pytest.param("modflow_nwt", marks=[pytest.mark.nwt, pytest.mark.slow]),
        pytest.param("modflow6", marks=[pytest.mark.mf6, pytest.mark.slow]),
        pytest.param("modflow6_irregular_tri", marks=[pytest.mark.mf6, pytest.mark.fast]),
        pytest.param("modflow6_voronoi", marks=[pytest.mark.mf6, pytest.mark.fast]),
    ],
)
def test_theis_confined_pumping_matches_analytical_reference(solver: str, tmp_path: Path) -> None:
    """Run the Theis model on the solver's grid and compare drawdowns to ``W(u)`` at (r, t) probes."""
    require_binaries("mfnwt" if solver == "modflow_nwt" else "mf6")

    if solver == "modflow_nwt":
        numerical, analytical = _build_and_run_theis_model_nwt(tmp_path)
    elif solver == "modflow6":
        numerical, analytical = _build_and_run_theis_model(tmp_path)
    else:
        numerical, analytical, _mesh = _build_and_run_theis_model_disv(tmp_path, solver)
    numerical_arr = np.asarray(numerical)
    analytical_arr = np.asarray(analytical)

    # Nash-Sutcliffe efficiency against the analytical trace.
    variance = float(np.sum((analytical_arr - analytical_arr.mean()) ** 2))
    residual = float(np.sum((numerical_arr - analytical_arr) ** 2))
    nse = 1.0 - residual / variance
    nse_min, max_rel_limit = DISV_LIMITS.get(solver, (THEIS_NSE_MIN, THEIS_MAX_REL_ERROR))
    assert_metric_above(
        "Nash-Sutcliffe efficiency of the drawdown, 9 probes", nse, nse_min, ideal=1.0
    )

    # Pointwise relative error at every (r, t) probe.
    relative_errors = np.abs(numerical_arr - analytical_arr) / np.maximum(
        np.abs(analytical_arr), 1e-12
    )
    max_rel = float(relative_errors.max())
    assert_metric_below("Largest relative drawdown error at a probe", max_rel, max_rel_limit)

    if solver != "modflow_nwt":  # the oracle holds the MF6 workspaces only
        compare_workspace_to_oracle("val_theis", tmp_path, tmp_path / "theis.hds")
