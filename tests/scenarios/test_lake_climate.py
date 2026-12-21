"""A project whose data give rain: its lake receives the rate times its surface, in MODFLOW 6.

The demo square with one lake on one cell, a stage-volume table of constant area, and a
record of 2 mm/day of rain and of runoff. The TOML declares neither. The square is 1 km2.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import numpy as np
import pandas

from hydromodpy.call import Call
from hydromodpy.config.load import load
from hydromodpy.data.source import Loaded, Record
from hydromodpy.grid import geometry
from hydromodpy.model.lakes import LakeOptions
from hydromodpy.pipeline.data import data_of
from hydromodpy.pipeline.mesh import mesh_of
from hydromodpy.pipeline.run import model_of, solver_of
from hydromodpy.pipeline.site import site_of
from hydromodpy.solvers import solve

PROJECTS = Path(__file__).parent / "projects"
AREA = 100.0  # m2, the surface of the lake at every stage
RAIN = 2.0 / 86400e3  # m/s
BASIN = 1.0e6  # m2, the 1000 m square


def test_the_loaded_rain_and_runoff_reach_the_lake(scratch: Path):
    import flopy
    import geopandas
    from shapely.geometry import box

    # a second layer under the lake: its bed connection needs a cell to leak into
    text = (PROJECTS / "demo_mf6.toml").read_text() + "\n[domain.layers]\nnlay = 2\n"
    (scratch / "project.toml").write_text(text)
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
    lake = LakeOptions(enabled=True, initial_stage=ground, bedleak=1e-6)
    sinks = config.flow.sinks_sources.model_copy(update={"lakes": {"l0": lake}})
    config = config.model_copy(
        update={"flow": config.flow.model_copy(update={"sinks_sources": sinks})}
    )
    days = np.arange(plain.time.start, plain.time.ends[-1], np.timedelta64(1, "D"))
    record = Record(stamps=days, values=np.full(days.size, 2.0), unit="mm/day", source="test")
    table = pandas.DataFrame(
        {
            "lake_id": "l0",
            "stage": [ground - 1, ground + 10],
            "volume": [0, 1100],
            "sarea": [AREA, AREA],
        }
    )
    loaded = {
        **step.loaded,
        "lake_geometry": Loaded(
            "lake_geometry",
            features=geopandas.GeoDataFrame(
                geometry=[box(x - 1, y - 1, x + 1, y + 1)], crs=grid.crs
            ),
        ),
        "lake_abacus": Loaded("lake_abacus", features=table),
        "precipitation": Loaded("precipitation", records=(record,)),
        "runoff": Loaded("runoff", records=(record,)),
    }
    step = dataclasses.replace(step, loaded=loaded)
    model = model_of(config, call, site, grid, name, options, step)
    np.testing.assert_allclose(model.lakes[0].forcings["rainfall"], RAIN, rtol=1e-12)
    land = (
        BASIN - geometry(grid).areas[cell]
    )  # the rain on the lake is its rainfall, it does not run off
    np.testing.assert_allclose(model.lakes[0].forcings["runoff"], RAIN * land, rtol=1e-12)

    sim = solve(model, name, options, Call.local(scratch / "run"))
    (path,) = sim.folder.glob("*.lak.obs.bin")
    data = flopy.utils.Mf6Obs(path, isBinary=True).get_data()
    (column,) = [n for n in data.dtype.names if n.lower().endswith("rainfall")]
    np.testing.assert_allclose(data[column], RAIN * AREA, rtol=1e-9)
