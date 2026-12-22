"""The demo run writes its static fields beside the heads in the flat root of `fields.zarr`.

Every stored array is checked against the Model it comes from, and the attributes the
store promises (cell_activity flags, basin rule and version, terrain rasters under
`terrain/<name>/`, CRS as CF grid-mapping) are checked for what they say.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from hydromodpy.config.load import load
from hydromodpy.pipeline.prepare import prepare
from hydromodpy.pipeline.run import run
from hydromodpy.store import FORMAT
from tests.small_project import small

PROJECTS = Path(__file__).parent / "projects"


def _group(run_folder: Path):
    import zarr

    return zarr.open_group(str(run_folder / "fields.zarr"), mode="r")


def read_key(run_folder: Path, key: str) -> np.ndarray:
    """One array of the run store by its path (`descent_receiver`, `head`, ...)."""
    array = _group(run_folder)[key.replace("|", "/")]
    return np.asarray(array[()] if array.shape == () else array[:])


def read_attrs(run_folder: Path, key: str) -> dict:
    """The attributes of one array of the run store."""
    return dict(_group(run_folder)[key.replace("|", "/")].attrs)


def test_the_demo_run_writes_its_static_fields(scratch):
    target = scratch / "project.toml"
    shutil.copy(PROJECTS / "demo_mf6.toml", target)
    project = load(target)
    done = run(project)
    model = prepare(project).model
    grid = model.grid

    folder = done.path
    top = np.asarray(model.column.top, dtype=np.float64).reshape(-1)
    botm = np.atleast_2d(np.asarray(model.column.botm, dtype=np.float64))
    layer_top = np.vstack([top.reshape(1, -1), botm[:-1]])
    assert np.array_equal(read_key(folder, "face_x"), np.asarray(grid.centres[:, 0]))
    assert read_key(folder, "face_node_connectivity").dtype == np.int32
    assert read_key(folder, "ground_altitude").dtype == np.float64
    assert np.array_equal(read_key(folder, "ground_altitude"), top)
    assert np.array_equal(read_key(folder, "layer_top"), layer_top)
    assert np.array_equal(read_key(folder, "layer_bottom"), botm)
    assert np.array_equal(read_key(folder, "cell_area"), np.asarray(grid.area, dtype=np.float64))
    assert np.array_equal(
        read_key(folder, "cell_activity"), np.asarray(model.column.idomain, "int8")
    )
    assert np.array_equal(read_key(folder, "descent_receiver"), np.asarray(model.descent.receiver))
    assert np.array_equal(read_key(folder, "descent_surface"), np.asarray(model.descent.surface))
    assert np.array_equal(read_key(folder, "open_water"), np.asarray(model.descent.lake_of) >= 0)
    assert read_key(folder, "descent_dam_foot").dtype == np.int64
    assert read_key(folder, "terrain/watershed_dem/values").shape == (20, 20)
    assert read_key(folder, "terrain/watershed_dem/x").shape == (20,)
    assert read_key(folder, "crs").dtype == np.int32
    assert read_key(folder, "catchment_fraction").shape == (grid.n_cells,)
    assert read_key(folder, "drain_altitude").shape == (grid.n_cells,)
    assert read_key(folder, "water_table_altitude").shape == (1, grid.n_cells)
    assert "water_table_depth" not in _group(folder)
    assert "seepage_mask" not in _group(folder)

    basin_attrs = read_attrs(folder, "descent_basin")
    assert basin_attrs["basin_rule"] == "largest_basin"
    assert basin_attrs["basin_version"] == FORMAT
    assert basin_attrs["basin_area_m2"] > 0.0

    activity_attrs = read_attrs(folder, "cell_activity")
    assert activity_attrs["flag_values"] == [-1, 0, 1]
    assert activity_attrs["flag_meanings"] == "pass_through inactive active"
    assert activity_attrs["missing_value"] == -128

    root_crs = read_attrs(folder, "crs")
    assert root_crs["grid_mapping_name"] and root_crs["crs_wkt"]
    raster = read_attrs(folder, "terrain/watershed_dem/values")
    assert raster["grid_mapping"] == "crs"
    from pyproj import CRS

    crs_attrs = read_attrs(folder, "terrain/watershed_dem/crs")
    assert CRS.from_cf(crs_attrs) == CRS.from_user_input(raster["crs"])


def test_the_mesh_read_back_from_a_run_is_the_mesh_of_the_project(scratch):
    """The cells, their zones, and the zones on the two sides of each contact line."""
    project = small(
        scratch,
        'mesh = { engine = "voronoi", cell_size = 200.0 }',
        'model.zones.halves = { names = ["west", "east"], x = ["50 %"] }',
        'model.K = { zones = "halves", values = { west = "1e-4 m/s", east = "1e-5 m/s" } }',
    )
    built, read = prepare(project).grid, run(project).grid()
    assert set(read.zone_names) == {"west", "east"}
    np.testing.assert_allclose(read.centres, built.centres)
    np.testing.assert_array_equal(read.cell_zone, built.cell_zone)
    for side in ("zone_left", "zone_right"):
        assert [read.zone_names[k] if k >= 0 else None for k in getattr(read.faces, side)] == [
            built.zone_names[k] if k >= 0 else None for k in getattr(built.faces, side)
        ]


def test_a_run_keeps_the_mean_recharge_it_was_given(scratch):
    done = run(small(scratch))
    rates = done.config()["model"]["recharge"]["values"]
    bounds = done.dataset()["time_bounds"].values
    days = (bounds[:, 1] - bounds[:, 0]).astype(float)
    rates[0] = np.average(rates, weights=days)  # the steady period takes the mean of all
    expected = np.average(rates, weights=days)
    assert done.dataset().attrs["mean_recharge_m_s"] == pytest.approx(expected * 1e-3 / 86400)


def test_the_catchment_is_the_domain_when_no_outlet_is_drawn(scratch):
    done = run(small(scratch))
    options = {"space": "catchment", "statistic": "sum", "every": "run"}
    (file,) = done.export("budget_drain", file="drain.csv", **options)
    drained = -pd.read_csv(file, comment="#").iloc[0]["budget_drain"]
    (file,) = done.export("discharge", file="q.csv", statistic="sum", every="run")
    assert drained == pytest.approx(pd.read_csv(file, comment="#")["discharge"][0], rel=1e-3)
