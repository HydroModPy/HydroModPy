"""Port of the export formats: every format reads back the same values on the same field.

One field of the run of `tests.unit.run_folders` (`head`, layer 0, first period, values
`100 + f` with NaN on cells 16-19) is exported through every format of `FORMATS` that
holds it, and each file is read back with the library that reads it in the field (xugrid,
rasterio, geopandas, meshio, pandas, gmsh) and compared to the values of the run.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from hydromodpy.runs import FORMATS, formats
from hydromodpy.runs.export import export
from tests.unit.run_folders import N_CELLS, make_run, triangle_grid_of

EXPECTED_HEAD = 100.0 + np.arange(N_CELLS)  # layer 0, first period; NaN on cells 16-19
EXPECTED_HEAD[16:] = np.nan


@pytest.fixture
def run(tmp_path):
    return make_run(tmp_path)


def test_the_registry_holds_one_format_per_name_with_str_keys():
    assert isinstance(FORMATS, dict) or hasattr(FORMATS, "keys")
    assert set(formats.FORMATS) == {
        "netcdf",
        "geotiff",
        "csv",
        "parquet",
        "geopackage",
        "shapefile",
        "vtu",
        "msh",
    }
    for name, writer in FORMATS.items():
        assert isinstance(name, str) and name
        assert writer.suffix.startswith(".")
        assert writer.writes and writer.instants in ("one", "many")
        assert callable(writer.function)


def _read_netcdf(path, run):
    import xugrid

    with xugrid.open_dataset(path) as dataset:
        values = np.asarray(dataset["head"].values[0], dtype=float)
        attrs = dict(dataset["head"].attrs)
    return values, attrs


def _read_geotiff(path, run):
    import rasterio

    from hydromodpy.grid import locate

    with rasterio.open(path) as src:
        band = src.read(1)
        nodata = src.nodata
        transform = src.transform
    band = np.where(band == nodata, np.nan, band)  # the fill of a cell with no data
    grid = run.grid()
    height, width = band.shape
    px = transform.c + (np.arange(width) + 0.5) * transform.a
    py = transform.f + (np.arange(height) + 0.5) * transform.e
    centres = np.column_stack([np.tile(px, height), np.repeat(py, width)])
    cell = locate(grid, centres)
    inside = cell >= 0
    out = np.full(len(centres), np.nan)
    out[inside] = band.ravel()[inside]
    return out, {"nodata": nodata}


def _read_vector(path, run):
    import geopandas as gpd

    frame = gpd.read_file(path)
    column = next(c for c in frame.columns if c != "geometry")
    return frame[column].to_numpy(float), {"crs": str(frame.crs)}


def _read_vtu(path, run):
    import meshio

    mesh = meshio.read(path)
    return np.asarray(mesh.cell_data["head"][0], dtype=float), {}


def _read_csv(path, run):
    frame = pd.read_csv(path)
    return frame["head"].to_numpy(float), dict(frame.iloc[0])


def _read_parquet(path, run):
    frame = pd.read_parquet(path)
    return frame["head"].to_numpy(float), {}


FIELD_READERS = {
    "netcdf": _read_netcdf,
    "geotiff": _read_geotiff,
    "geopackage": _read_vector,
    "shapefile": _read_vector,
    "vtu": _read_vtu,
}


@pytest.mark.parametrize("name", sorted(FIELD_READERS), ids=sorted(FIELD_READERS))
def test_a_mesh_field_reads_back_the_same_values_in_every_format_that_holds_it(name, run):
    request = {"variable": "head", "layer": 0, "time": "first", "format": name}
    if name == "geotiff":
        request["resolution"] = 10.0
    paths = export(run, request)
    assert len(paths) == 1
    values, _ = FIELD_READERS[name](paths[0], run)
    np.testing.assert_allclose(values, EXPECTED_HEAD, rtol=0, atol=1e-6, equal_nan=True)


def test_a_series_reads_back_the_same_value_in_csv_and_parquet(run):
    # catchment mean of head, layer 0, first period: 132500 / 1250 = 106
    for name in ("csv", "parquet"):
        paths = export(
            run,
            {"variable": "head", "space": "catchment", "layer": 0, "time": "first", "format": name},
        )
        values, _ = (_read_csv if name == "csv" else _read_parquet)(paths[0], run)
        np.testing.assert_allclose(values, [106.0])


def test_a_table_reads_back_the_same_rows_in_parquet(run):
    paths = export(run, {"variable": "budgets", "format": "parquet"})
    frame = pd.read_parquet(paths[0]).drop(columns=["run_id"])
    original = run.table("budgets").drop(columns=["run_id"])
    pd.testing.assert_frame_equal(
        frame.reset_index(drop=True), original.reset_index(drop=True), check_dtype=False
    )


def test_the_mesh_reads_back_in_msh(tmp_path):
    run = make_run(tmp_path, name="tri", grid=triangle_grid_of())
    paths = export(run, {"variable": "mesh", "format": "msh"})
    from hydromodpy.mesh.msh import read_msh

    triangulation = read_msh(paths[0])
    grid = run.grid()
    assert triangulation.triangles.shape == (grid.n_cells, 3)
    np.testing.assert_allclose(
        np.sort(triangulation.vertices, axis=0), np.sort(grid.vertices, axis=0)
    )


def test_every_format_writes_under_the_exports_of_the_run(run):
    for name in sorted(FORMATS):
        if name in FIELD_READERS:
            request = {"variable": "head", "layer": 0, "time": "first", "format": name}
            if name == "geotiff":
                request["resolution"] = 10.0
        elif name in ("csv", "parquet"):
            request = {"variable": "discharge", "format": name}
        elif name == "msh":
            continue
        else:
            continue
        for path in export(run, request):
            assert path.is_relative_to(run.path / "exports")
    assert run.problems() == []
