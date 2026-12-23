"""Refusals of the MODPATH 6 transport, one input per row: error class and code.

The option rows play the Pydantic validators of [transport.<label>] with solver =
"modpath". The build rows solve one small NWT flow first, then refuse what the build
refuses: a mesh MODPATH reads no DIS grid of, a run with drains but no recharge, a release
raster off the grid or gone, a borehole below the aquifer, a draw larger than the release,
the files of the flow gone, and a flow MODPATH does not follow.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.model import Model
from hydromodpy.model.boundaries import Drain
from hydromodpy.solvers import Sim, refuse_the_flow, solve
from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.solvers.modflow_nwt import flow as nwt
from hydromodpy.solvers.modflow_nwt import particles as modpath
from hydromodpy.solvers.modflow_nwt.particles import Options
from tests.scenarios.test_modpath_runs import strip


def solved_flow(scratch: Path, **model_kw) -> tuple[Model, Sim, Call]:
    model = strip(3600.0, **model_kw)
    call = Call.local(scratch)
    flow = solve(model, "modflow_nwt", nwt.Options(), call)
    return model, flow, call


# --- the options ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "match"),
    [
        ({"direction": "custom"}, "no starting location"),
        ({"direction": "sideways"}, "'forward' or 'backward'"),
        ({"bore_depth": [2.0, 0.0]}, "bore_depth"),
        ({"bore_depth": [-1.0]}, "bore_depth"),
        ({"bore_depth": [2.0], "zloc_div": True}, "no layer left to divide"),
        ({"draw": 0}, "greater than or equal to 1"),
        ({"porosity": 1.5}, "less than or equal to 1"),
        ({"no_such_key": 1}, "extra"),
    ],
)
def test_the_options_refuse_the_input(options, match):
    with pytest.raises(ValidationError, match=match):
        Options.model_validate(options)


# --- the build -----------------------------------------------------------------------------


def test_the_transport_refuses_a_flow_it_does_not_follow():
    with pytest.raises(SolverError, match="E407"):
        refuse_the_flow("modpath", modpath.REQUIRES, "modflow6", mf6.WRITES)


def test_a_mesh_without_a_dis_grid_is_refused(scratch):
    model, flow, call = solved_flow(scratch)
    grid = dataclasses.replace(model.grid, engine="triangle", shape=None)
    model = dataclasses.replace(model, grid=grid)
    with pytest.raises(SolverError, match="E407"):
        solve(model, "modpath", Options(porosity=0.2), call, upstream=(flow,))


def test_a_run_with_drains_but_no_recharge_is_refused(scratch):
    n = strip(3600.0).grid.n_cells
    drain = Drain(
        layers=np.zeros(n, dtype=np.int64),
        cells=np.arange(n),
        elevation=np.full(n, 8.0),
        conductance=np.full(n, 1e-3),
    )
    model, flow, call = solved_flow(scratch, recharge_m_s=None)
    model = dataclasses.replace(model, boundaries=(drain,), recharge=None)
    with pytest.raises(SolverError, match="E407"):
        solve(model, "modpath", Options(porosity=0.2), call, upstream=(flow,))


def test_a_release_raster_gone_is_refused(scratch):
    model, flow, call = solved_flow(scratch)
    options = Options(porosity=0.2, release="gone.tif")
    with pytest.raises(SolverError, match="E405"):
        solve(model, "modpath", options, call, upstream=(flow,))


def test_a_release_raster_off_the_grid_is_refused(scratch):
    import rasterio

    model, flow, call = solved_flow(scratch)
    raster = scratch / "off.tif"
    with rasterio.open(
        raster,
        "w",
        driver="GTiff",
        height=2,
        width=2,
        count=1,
        dtype="float32",
        transform=rasterio.Affine(10.0, 0.0, 0.0, 0.0, -10.0, 20.0),
    ) as dst:
        dst.write(np.ones((2, 2), dtype=np.float32), 1)
    options = Options(porosity=0.2, release=str(raster))
    with pytest.raises(SolverError, match="E405"):
        solve(model, "modpath", options, call, upstream=(flow,))


def test_a_borehole_below_the_aquifer_is_refused(scratch):
    model, flow, call = solved_flow(scratch)
    options = Options(porosity=0.2, bore_depth=[50.0])
    with pytest.raises(SolverError, match="E405"):
        solve(model, "modpath", options, call, upstream=(flow,))


def test_a_draw_larger_than_the_release_is_refused(scratch):
    model, flow, call = solved_flow(scratch)
    n_active = 3 * 8  # the two held columns are not active
    options = Options(porosity=0.2, draw=n_active)
    with pytest.raises(SolverError, match="E405"):
        solve(model, "modpath", options, call, upstream=(flow,))


def test_a_flow_whose_files_are_gone_is_refused(scratch):
    model, flow, call = solved_flow(scratch)
    empty = scratch / "empty"
    empty.mkdir()
    flow = dataclasses.replace(flow, folder=empty)
    with pytest.raises(SolverError, match="E406"):
        solve(model, "modpath", Options(porosity=0.2), call, upstream=(flow,))


def test_a_porosity_the_specific_yield_cannot_replace_is_refused(scratch):
    model, flow, call = solved_flow(scratch)
    model = dataclasses.replace(model, Sy=np.zeros_like(model.Sy))
    with pytest.raises(SolverError, match="E405"):
        solve(model, "modpath", Options(), call, upstream=(flow,))
