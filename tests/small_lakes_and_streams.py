"""Small MODFLOW 6 models with a lake or a river, on a 3 x 3 grid of two layers."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import numpy as np

from hydromodpy.call import Call
from hydromodpy.model import Model
from hydromodpy.model.boundaries import FixedHead
from hydromodpy.model.column import Column
from hydromodpy.model.initial import SolvedState
from hydromodpy.model.lake_cells import apply_lake_mask
from hydromodpy.model.lakes import Lake, Outlet, lake_connections
from hydromodpy.model.streams import ReachNetwork
from hydromodpy.model.transfers import Transfer
from hydromodpy.solvers.modflow6.packages import Options
from hydromodpy.time import TimeAxis

RAIN_M_S = 1.0e-7
EVAP_M_S = 5.0e-8
RUNOFF_M3_S = 4.0e-4
WITHDRAWAL_M3_S = 2.0e-4
INFLOW_M3_S = 1.0e-3
STEP_S = 86400.0


def row_grid():
    from hydromodpy.grid import Grid

    cell = 10.0
    vertices = np.array([(x, y) for y in np.arange(4) * cell for x in np.arange(4) * cell])
    cells = np.array(
        [
            [r * 4 + c, r * 4 + c + 1, r * 4 + c + 5, r * 4 + c + 4]
            for r in range(3)
            for c in range(3)
        ],
        dtype=np.int64,
    )
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(3, 3),
        crs="EPSG:2154",
    )


def two_periods() -> TimeAxis:
    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    return TimeAxis(
        start=t0,
        ends=t0 + np.arange(1, 3, dtype="timedelta64[D]"),
        steady=np.array([False, False]),
        nstp=np.ones(2, dtype=np.int64),
        tsmult=np.ones(2),
    )


def base_model(grid, column, **kwargs) -> Model:
    n = grid.n_cells
    nlay = column.botm.shape[0]
    chd = FixedHead(
        name="sides",
        where="west",
        layers=np.array([0, 0, 1, 1][: 2 * nlay]),
        cells=np.array([0, n - 1] * nlay),
        head=np.tile(np.array([8.0, 6.0, 2.0, 1.0][: 2 * nlay]), (2, 1)),
    )
    base = {
        "grid": grid,
        "column": column,
        "ground": np.asarray(column.top, dtype=float),
        "K": np.full((nlay, n), 1e-4),
        "K33": np.full((nlay, n), 1e-5),
        "Sy": np.full((nlay, n), 0.2),
        "Ss": np.full((nlay, n), 1e-5),
        "time": two_periods(),
        "recharge": np.full((2, n), 1e-9),
        "boundaries": (chd,),
        "initial": SolvedState(head=np.full((nlay, n), 5.0), solver="modflow6"),
    }
    base.update(kwargs)
    return Model(**base)


def plain_column(grid):
    n = grid.n_cells
    return Column(
        ground=np.full(n, 10.0),
        top=np.full(n, 10.0),
        botm=np.stack([np.full(n, 5.0), np.full(n, 0.0)]),
        idomain=np.ones((2, n), dtype=np.int32),
    )


def spilling_lake_model() -> Model:
    """A lake on the centre cell that stands above the aquifer and above its MANNING outlet."""
    outlet = Outlet(
        index=0,
        lake=0,
        kind="MANNING",
        invert=8.0,
        width=2.0,
        rough=0.05,
        slope=0.01,
        receiver=-1,
    )
    forcings = {
        "rainfall": np.full(2, RAIN_M_S),
        "evaporation": np.full(2, EVAP_M_S),
        "runoff": np.full(2, RUNOFF_M3_S),
        "inflow": np.full(2, INFLOW_M3_S),
        "withdrawal": np.full(2, WITHDRAWAL_M3_S),
    }
    lake = replace(one_lake((outlet,)), start_stage=9.0, forcings=forcings)
    grid = row_grid()
    column = apply_lake_mask(plain_column(grid), {"l0": [4]}, occupied_layers=1)
    model = base_model(grid, column, lakes=(lake,))
    # aquifer heads between the lake bed (5 m) and the stage, so both layers stay wet
    (chd,) = model.boundaries
    wet = replace(chd, head=np.tile([7.0, 6.0, 7.0, 6.0], (2, 1)))
    start = SolvedState(head=np.full((2, grid.n_cells), 7.0), solver="modflow6")
    return replace(model, boundaries=(wet,), initial=start)


def sfr_model(factor: float | None) -> Model:
    """Two reaches chained 0 -> 1, 0.05 m3/s inflow on reach 0; a FACTOR mover 0 -> 1 when
    `factor` is not None."""
    grid = row_grid()
    net = ReachNetwork(
        name="net0",
        cell=np.array([3, 4], dtype=np.int64),
        layer=np.array([0, 0], dtype=np.int64),
        rlen=np.array([10.0, 10.0]),
        rwid=np.array([2.0, 2.0]),
        rgrd=np.array([0.01, 0.01]),
        rtp=np.array([9.5, 8.5]),
        rbth=np.array([1.0, 1.0]),
        rhk=np.array([1e-7, 1e-7]),
        man=np.array([0.03, 0.03]),
        ustrf=np.array([1.0, 1.0]),
        strahler=np.array([1, 1], dtype=np.int64),
        area_km2=np.array([1.0, 1.0]),
        headwater=np.array([True, False]),
        terminal=np.array([False, True]),
        terminal_lake=np.array([-1, -1], dtype=np.int64),
        up_ptr=np.array([0, 0, 1], dtype=np.int64),
        up_val=np.array([0], dtype=np.int64),
        down_ptr=np.array([0, 1, 1], dtype=np.int64),
        down_val=np.array([1], dtype=np.int64),
        inflow=np.array([[5e-2, 0.0], [5e-2, 0.0]]),
    )
    transfers = () if factor is None else (Transfer("reach", 0, "reach", 1, "FACTOR", factor),)
    return base_model(grid, plain_column(grid), rivers=(net,), transfers=transfers)


def solve_model(model: Model, scratch: Path, forcing_mode: str = "auto", **options):
    """Solve with the target modflow6 solver on a lenient IMS, return the Sim."""
    from hydromodpy.solvers import solve

    asked = {
        "complexity": "simple",
        "outer_dvclose": 1e-8,
        "inner_dvclose": 1e-9,
        "linear_acceleration": "bicgstab",
        "outer_maximum": 100,
        "inner_maximum": 100,
        "newton": False,
        "lak_forcing_mode": forcing_mode,
    }
    options = Options(**(asked | options))
    return solve(model, "modflow6", options, Call.local(scratch / "m"))


def gwf_of(scratch: Path, nper: int = 1):
    """A bare flopy GWF model in its own simulation, as mf6.build makes it."""
    import flopy

    sim = flopy.mf6.MFSimulation(sim_name="t", sim_ws=str(scratch), verbosity_level=0)
    flopy.mf6.ModflowTdis(
        sim, nper=nper, perioddata=[(STEP_S, 1, 1.0)] * nper, time_units="seconds"
    )
    return flopy.mf6.ModflowGwf(sim, modelname="t")


def small_model(**kwargs) -> Model:
    """A Model on the 3x3 grid with whatever `kwargs` replaces."""
    grid = row_grid()
    return base_model(grid, plain_column(grid), **kwargs)


def one_lake(outlets: tuple = ()) -> Lake:
    grid = row_grid()
    column = apply_lake_mask(plain_column(grid), {"l0": [4]}, occupied_layers=1)
    conn = lake_connections(
        grid, column, lake_index=0, lake_id="l0", cells=[4], bedleak=1e-5, occupied_layers=1
    )
    return Lake(
        id="l0",
        cells=np.array([4], dtype=np.int64),
        conn_layer=conn[0],
        conn_cell=conn[1],
        conn_kind=conn[2],
        conn_bedleak=conn[3],
        conn_belev=conn[4],
        conn_telev=conn[5],
        conn_len=conn[6],
        conn_width=conn[7],
        table_stage=np.array([5.0, 7.0, 10.0]),
        table_volume=np.array([0.0, 200.0, 500.0]),
        table_sarea=np.array([100.0, 100.0, 100.0]),
        start_stage=6.0,
        surfdep=None,
        outlets=outlets,
        forcings={},
        steady_hold=False,
    )


def one_network() -> ReachNetwork:
    return ReachNetwork(
        name="net0",
        cell=np.array([0], dtype=np.int64),
        layer=np.array([0], dtype=np.int64),
        rlen=np.array([10.0]),
        rwid=np.array([2.0]),
        rgrd=np.array([0.01]),
        rtp=np.array([9.0]),
        rbth=np.array([1.0]),
        rhk=np.array([1e-5]),
        man=np.array([0.035]),
        ustrf=np.array([1.0]),
        strahler=np.array([1], dtype=np.int64),
        area_km2=np.array([1.0]),
        headwater=np.array([True]),
        terminal=np.array([True]),
        terminal_lake=np.array([-1], dtype=np.int64),
        up_ptr=np.array([0, 0], dtype=np.int64),
        up_val=np.array([], dtype=np.int64),
        down_ptr=np.array([0, 0], dtype=np.int64),
        down_val=np.array([], dtype=np.int64),
    )
