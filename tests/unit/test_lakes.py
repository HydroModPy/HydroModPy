"""Lake catchments on the D8 grid, against HydroModPy 2 on the Cheze valley pointer."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from shapely.geometry import box

from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.lakes import lake_catchments

ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle"
    "/cases/projects/cheze_valley/cheze_valley/products.npz"
)
LAKE_FILE = Path("/home/bb/.cache/hmp-frozen/74654eb1d/tests/data/sfr_cheze/lake_geometry.gpkg")
WATERSHED = [box(300000, 6700000, 302500, 6702000)]


def east_grid() -> Raster:
    """A 6 x 6 grid of 10 m cells where every cell drains east."""
    pointer = np.full((6, 6), 2, dtype="int16")
    return Raster(pointer, (10.0, 0.0, 0.0, 0.0, -10.0, 60.0), "EPSG:2154", -32768.0)


# (lake polygons, watershed, areas in m2)
SYNTHETIC = [
    ({"a": box(30, 20, 50, 40)}, [], {"a": 1000.0}),
    ({"a": box(30, 20, 50, 40), "b": box(0, 0, 60, 10)}, [], {"a": 1000.0, "b": 600.0}),
    # The second lake is upstream of the first: the first keeps the ground before it.
    ({"a": box(40, 20, 60, 40), "b": box(10, 20, 20, 40)}, [], {"a": 800.0, "b": 400.0}),
    ({"a": box(30, 20, 50, 40)}, [box(0, 0, 24, 60)], {"a": 400.0}),
    # Smaller than a cell: the cell it touches counts.
    ({"a": box(32, 22, 35, 25)}, [], {"a": 400.0}),
    ({"a": box(500, 500, 510, 510)}, [], {"a": 0.0}),
]


@pytest.mark.parametrize(("lakes", "watershed", "expected"), SYNTHETIC)
def test_synthetic_east_grid(lakes, watershed, expected):
    assert lake_catchments(east_grid(), lakes, watershed) == expected


def test_no_lake_gives_no_area():
    assert lake_catchments(east_grid(), {}) == {}


@pytest.mark.skipif(
    not (ORACLE.exists() and LAKE_FILE.exists()), reason="oracle or lake file missing"
)
def test_cheze_valley_against_v2():
    import geopandas as gpd

    products = np.load(ORACLE)
    pointer = Raster(
        products["terrain|dem_direc|values"],
        tuple(products["terrain|dem_direc|transform"]),
        "EPSG:2154",
        -32768.0,
    )
    lake = gpd.read_file(LAKE_FILE).to_crs(2154).geometry.iloc[0]
    # Values given by lake_contributing_areas_m2 of the v2 on the same pointer.
    assert lake_catchments(pointer, {"a": lake}) == {"a": 4740000.0}
    both = {"a": lake, "b": box(300400, 6701500, 300600, 6701700)}
    assert lake_catchments(pointer, both, WATERSHED) == {"a": 3801250.0, "b": 170000.0}
