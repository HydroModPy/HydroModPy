"""A littoral lake that drains: at each step the runoff of its emerged bed goes to the pool.

Three lake cells of 100 m2 with beds at 7, 8 and 9 m. A withdrawal drains the lake, so the
stage falls through the beds. The observed lake runoff of each step is the base of the period plus
the catchment rate times the area emerged at the stage of the previous step.
"""

from __future__ import annotations

import dataclasses
import shutil
from pathlib import Path

import numpy as np
import pandas
import pytest

from hydromodpy.call import Call
from hydromodpy.config.load import load
from hydromodpy.data.source import Loaded, Raster, Record
from hydromodpy.grid import Grid
from hydromodpy.model import Model
from hydromodpy.model.boundaries import FixedHead
from hydromodpy.model.column import Column
from hydromodpy.model.initial import SolvedState
from hydromodpy.model.lake_bed import LakeBed
from hydromodpy.model.lakes import Lake, LakeOptions, lake_connections
from hydromodpy.pipeline.data import data_of
from hydromodpy.pipeline.mesh import mesh_of
from hydromodpy.pipeline.run import model_of, solver_of
from hydromodpy.pipeline.site import site_of
from hydromodpy.solvers import solve
from hydromodpy.solvers.mf6 import Options, ProcessSpecific, Runtime, solve_start
from hydromodpy.time import TimeAxis

PROJECTS = Path(__file__).parent / "projects"
CELLS = [3, 4, 5]
BED = np.array([7.0, 8.0, 9.0])  # m
AREA = 100.0  # m2 per cell
NSTP = 5
RATE = np.array([2.0e-7, 5.0e-7, 3.0e-7])  # m/s
BASE = np.array([1.0e-5, 3.0e-5, 2.0e-5])  # m3/s
START_STAGE = 9.05  # m
WITHDRAWAL = 3.0e-4  # m3/s, drains the lake through the beds


def draining_lake(band: bool) -> Model:
    xs = np.arange(4) * 10.0
    vertices = np.array([(x, y) for y in xs for x in xs])
    cells = np.array(
        [
            [r * 4 + c, r * 4 + c + 1, r * 4 + c + 5, r * 4 + c + 4]
            for r in range(3)
            for c in range(3)
        ]
    )
    grid = Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(3, 3),
        crs="EPSG:2154",
    )
    top = np.full(9, 10.0)
    top[CELLS] = BED
    column = Column(
        ground=top,
        top=top,
        botm=np.stack([top - 5.0, np.full(9, 0.0)]),  # one thickness, no top is raised
        idomain=np.ones((2, 9), dtype=np.int32),
    )
    conn = lake_connections(
        grid,
        column,
        lake_index=0,
        lake_id="l0",
        cells=CELLS,
        bedleak=2.0e-6,
        dynamic_area=True,
        bank_seepage=False,
    )
    lake = Lake(
        id="l0",
        cells=np.array(CELLS),
        **conn._asdict(),
        table_stage=np.array([7.0, 8.0, 9.0, 10.0]),
        table_volume=np.array([0.0, 100.0, 300.0, 600.0]),
        table_sarea=np.array([100.0, 100.0, 200.0, 300.0]),
        start_stage=START_STAGE,
        surfdep=None,
        outlets=(),
        forcings={"runoff": BASE, "withdrawal": np.full(3, WITHDRAWAL)},
        steady_hold=False,
        band_runoff_rate=RATE if band else None,
    )
    bed = LakeBed(
        bed_by_cell=dict(zip(CELLS, BED, strict=True)),
        area_by_cell=dict.fromkeys(CELLS, AREA),
        occupied_layers=1,
        occupied_by_cell={},
        marnage=True,
        abacus_stage=None,
        abacus_sarea=None,
        abacus_volume=None,
        sim_volume=None,
        sim_sarea=None,
        diagnostics={},
    )
    chd = FixedHead(
        name="sides",
        where="west",
        layers=np.array([0, 0, 1, 1]),
        cells=np.array([0, 8, 0, 8]),
        head=np.full((3, 4), 5.5),
    )
    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    time = TimeAxis(
        start=t0,
        ends=t0 + np.arange(1, 4) * np.timedelta64(5, "D"),
        steady=np.zeros(3, dtype=bool),
        nstp=np.full(3, NSTP),
        tsmult=np.ones(3),
    )
    return Model(
        grid=grid,
        column=column,
        ground=top,
        K=np.full((2, 9), 1e-5),
        K33=np.full((2, 9), 1e-6),
        Sy=np.full((2, 9), 0.1),
        Ss=np.full((2, 9), 1e-5),
        time=time,
        recharge=np.zeros((3, 9)),
        boundaries=(chd,),
        initial=SolvedState(head=np.full((2, 9), 6.0), solver="modflow6"),
        lakes=(lake,),
        lake_bed={"l0": bed},
    )


def observed(model: Model, folder: Path, mode: str, **runtime) -> dict[str, np.ndarray]:
    """The stage [m] and the runoff [m3/s] of the lake at each time step."""
    import flopy

    options = Options(
        name="m",
        runtime=Runtime(mf6_outer_dvclose=1e-9, mf6_inner_dvclose=1e-10, **runtime),
        process_specific=ProcessSpecific(lak_forcing_mode=mode),
    )
    sim = solve(model, "modflow6", options, Call.local(folder))
    (path,) = sim.folder.glob("*.lak.obs.bin")
    data = flopy.utils.Mf6Obs(path, isBinary=True).get_data()
    columns = {name.lower(): name for name in data.dtype.names}
    return {
        key: np.array(data[columns[next(c for c in columns if c.endswith(key))]])
        for key in ("stage", "runoff")
    }


def emerged_area(stage: np.ndarray) -> np.ndarray:
    return AREA * (BED[None, :] >= stage[:, None]).sum(axis=1)


@pytest.mark.parametrize("mode", ["inline", "ts6"])
def test_the_lake_runoff_is_the_base_plus_the_emerged_band(scratch: Path, mode):
    seen = observed(draining_lake(band=True), scratch, mode)
    previous = np.concatenate(([START_STAGE], seen["stage"][:-1]))
    period = np.repeat(np.arange(3), NSTP)
    area = emerged_area(previous)
    assert len(set(area)) > 2  # the stage crosses the beds
    assert np.any(area != emerged_area(seen["stage"]))  # the lag shows
    np.testing.assert_allclose(seen["runoff"], BASE[period] + RATE[period] * area, rtol=1e-9)


def test_without_the_option_the_lake_runoff_is_the_base(scratch: Path):
    model = draining_lake(band=False)
    seen = observed(model, scratch, "inline")
    np.testing.assert_allclose(seen["runoff"], BASE[np.repeat(np.arange(3), NSTP)], rtol=1e-9)


def test_a_start_solve_sheds_the_band_too(scratch: Path):
    import flopy

    model = draining_lake(band=True)
    lake = dataclasses.replace(model.lakes[0], start_stage=8.5, forcings={"runoff": BASE})
    model = dataclasses.replace(model, lakes=(lake,))
    solve_start(model, Options(name="m"), Call.local(scratch), scratch / "start")
    (path,) = (scratch / "start").glob("*.lak.obs.bin")
    data = flopy.utils.Mf6Obs(path, isBinary=True).get_data()
    (column,) = [name for name in data.dtype.names if name.lower().endswith("runoff")]
    assert data[column][0] == pytest.approx(BASE[0] + RATE[0] * AREA, rel=1e-9)


def test_the_loaded_runoff_of_a_project_reaches_its_lake(scratch: Path):
    import geopandas
    from shapely.geometry import box

    shutil.copy(PROJECTS / "demo_mf6.toml", scratch / "project.toml")
    config = load(scratch / "project.toml")
    call = Call.local(scratch)
    site = site_of(config.geographic, config.data, call)
    grid = mesh_of(config.mesh, config.geographic, site, call)
    name, options = solver_of(config)
    step = data_of(config, site, call)
    plain = model_of(config, call, site, grid, name, options, step)

    cell = int(np.argmin(np.hypot(*(grid.centres - grid.centres.mean(axis=0)).T)))
    x, y = grid.centres[cell]
    ground = float(plain.column.top[cell])
    carve = {
        "enabled": True,
        "dynamic_area": True,
        "exposed_band_runoff": True,
        "reconcile_to_abacus": False,
    }
    lake = LakeOptions(enabled=True, initial_stage=ground, bedleak=1e-6, bed_reconstruction=carve)
    sinks = config.flow.sinks_sources.model_copy(update={"lakes": {"l0": lake}})
    flow = config.flow.model_copy(update={"sinks_sources": sinks})
    config = config.model_copy(update={"flow": flow})
    raster = Raster(
        values=np.full((40, 40), ground - 1.0),
        transform=(5.0, 0.0, x - 100.0, 0.0, -5.0, y + 100.0),
        crs=grid.crs,
        nodata=None,
    )
    shore = geopandas.GeoDataFrame(geometry=[box(x - 1, y - 1, x + 1, y + 1)], crs=grid.crs)
    table = pandas.DataFrame(
        {"lake_id": "l0", "stage": [ground - 1, ground], "volume": [0, 100], "sarea": [50, 100]}
    )
    days = np.arange(plain.time.start, plain.time.ends[-1], np.timedelta64(1, "D"))
    if days.size == 0:
        days = np.array([plain.time.start])
    record = Record(stamps=days, values=np.full(days.size, 2.0), unit="mm/day", source="test")
    loaded = {
        **step.loaded,
        "lake_geometry": Loaded("lake_geometry", features=shore),
        "lake_bathymetry": Loaded(
            "lake_bathymetry", rasters=(raster,), files=(scratch / "bed.tif",)
        ),
        "lake_abacus": Loaded("lake_abacus", features=table),
        "runoff": Loaded("runoff", records=(record,)),
    }
    step = dataclasses.replace(step, loaded=loaded)
    model = model_of(config, call, site, grid, name, options, step)
    np.testing.assert_allclose(model.lakes[0].band_runoff_rate, 2.0 / 86400e3, rtol=1e-12)
