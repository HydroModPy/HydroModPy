"""A mesh of one cell reads the area mean of a grid, and its solver the recharge of the Model."""

from __future__ import annotations

import dataclasses
import shutil
from pathlib import Path

import numpy as np
import pytest
import xarray as xr
from shapely.geometry import box

from hydromodpy.call import Call
from hydromodpy.config.load import load
from hydromodpy.data.source import Loaded
from hydromodpy.errors import ConfigError, DataError
from hydromodpy.grid import Grid
from hydromodpy.model import ModelOptions, build
from hydromodpy.model.column import layered_column
from hydromodpy.pipeline.prepare import prepare
from hydromodpy.pipeline.run import run
from hydromodpy.solvers import SOLVERS, solve
from hydromodpy.terrain.dem import Site
from hydromodpy.time import axis

MM = 1.0e-3 / 86400.0
PROJECT = Path(__file__).parents[1] / "scenarios" / "projects" / "reservoir_basin.toml"
TIME = axis("2003-01-01", "2003-01-04", 2, "day", first_period_steady=True)


def _catchment() -> tuple[Grid, Site]:
    """A square catchment of 40 m, meshed as one cell."""
    ring = np.array([(0.0, 0.0), (40.0, 0.0), (40.0, 40.0), (0.0, 40.0)])
    grid = Grid(
        vertices=ring,
        cells=np.array([[0, 1, 2, 3]]),
        centres=np.array([[20.0, 20.0]]),
        engine="catchment",
        crs="EPSG:2154",
    )
    site = Site(
        dem=np.full((4, 4), 10.0),
        xmin=0.0,
        ymax=40.0,
        dx=10.0,
        dy=10.0,
        crs="EPSG:2154",
        nodata=-9999.0,
        outline=None,
        polygons={"watershed": box(0.0, 0.0, 40.0, 40.0)},
    )
    return grid, site


def _rain(values: np.ndarray, x: np.ndarray, y: np.ndarray) -> Loaded:
    """Four days of a recharge grid in mm/day, the same field each day."""
    stamps = np.datetime64("2003-01-01", "ns") + np.arange(4).astype("timedelta64[D]")
    data = np.broadcast_to(values, (4, y.size, x.size))
    ds = xr.Dataset(
        {"recharge": (("time", "y", "x"), data)}, coords={"time": stamps, "y": y, "x": x}
    )
    return Loaded("recharge", fields=(ds,))


def _build(loaded: Loaded | None = None, **options):
    grid, site = _catchment()
    loaded = {} if loaded is None else {"recharge": loaded}
    return build(
        ModelOptions(K="1e-4 m/s", **options), TIME, grid, site, layered_column, loaded=loaded
    )


CENTRES = np.array([5.0, 15.0, 25.0, 35.0])


def _one_wet_pixel() -> np.ndarray:
    values = np.ones((4, 4))
    values[2, 2] = 9.0  # the pixel nearest to the centre of the cell
    return values


@pytest.mark.parametrize(
    ("values", "x", "y", "mean"),
    [
        (_one_wet_pixel(), CENTRES, CENTRES, 1.5),
        (np.array([[1.0, 2.0, 3.0, 6.0]]), CENTRES, np.array([20.0]), 3.0),  # one row
    ],
)
def test_one_cell_reads_the_area_mean_of_a_grid(values, x, y, mean):
    model = _build(_rain(values, x, y))
    np.testing.assert_allclose(model.recharge, mean * MM, rtol=1e-12)
    np.testing.assert_allclose(model.recharge_native.rates, np.full(4, mean * MM), rtol=1e-12)


def test_one_cell_refuses_a_pixel_without_data_in_the_catchment():
    values = np.ones((4, 4))
    values[0, 0] = np.nan
    with pytest.raises(DataError) as caught:
        _build(_rain(values, CENTRES, CENTRES))
    assert caught.value.code == "E209"


def test_the_reservoir_integrates_the_recharge_a_script_changed(scratch):
    model = _build(_rain(_one_wet_pixel(), CENTRES, CENTRES))
    options = SOLVERS["linear_reservoir"].Options(time_constant="30 days")

    def discharge(one):
        sim = solve(one, "linear_reservoir", options, Call.local(scratch))
        return sim.native["frame"]["discharge_m3_s"].to_numpy()

    halved = dataclasses.replace(model, recharge=0.5 * model.recharge)
    np.testing.assert_allclose(discharge(halved), 0.5 * discharge(model), rtol=1e-12)


def test_a_run_of_a_changed_recharge_is_not_the_run_of_the_record(scratch):
    file = scratch / "project.toml"
    shutil.copy(PROJECT, file)
    project = load(file)
    call = Call.local(scratch)
    model = prepare(project, call).model

    def mean_discharge(**asked):
        series = run(project, call, **asked).table("timeseries")
        return series[series["variable"] == "discharge"]["value"].mean()

    halved = dataclasses.replace(model, recharge=0.5 * model.recharge)
    plain = mean_discharge()
    assert mean_discharge(model=halved) == pytest.approx(0.5 * plain, rel=1e-12)


@pytest.mark.parametrize(
    "recharge", [None, {"value": 1.0, "unit": "mm/day"}], ids=["no recharge", "positive recharge"]
)
def test_an_evapotranspiration_without_any_rate_is_refused(recharge):
    with pytest.raises(ConfigError) as caught:
        _build(recharge=recharge, evapotranspiration={"extinction_depth": "3 m"})
    assert caught.value.code == "E102"


def test_an_evapotranspiration_without_a_rate_takes_a_negative_recharge():
    model = _build(
        recharge={"value": -1.0, "unit": "mm/day"},
        evapotranspiration={"extinction_depth": "3 m"},
    )
    np.testing.assert_allclose(model.evaporation.rate, MM)
    assert model.evaporation.depth == 3.0


def test_the_defaults_of_a_negative_recharge_do_not_depend_on_the_table():
    recharge = {"value": -1.0, "unit": "mm/day"}
    without, empty = _build(recharge=recharge), _build(recharge=recharge, evapotranspiration={})
    deeper = _build(recharge=recharge, evapotranspiration={"extinction_depth": "3 m"})
    assert (without.evaporation.depth, empty.evaporation.depth) == (1.0, 1.0)
    for model in (empty, deeper):  # writing the depth alone does not lower the surface
        np.testing.assert_array_equal(model.evaporation.surface, without.evaporation.surface)
