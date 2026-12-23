"""The terrain engine gives the numbers of Whitebox Workflows 1.3.5, the engine of HydroModPy 2.

`whitebox_reference.npz` holds what Whitebox gave on 56 x 64 cells of 75 m of the example DEM
of the Armorican massif, with a corner and a hole with no data and one flat added. Every array
must be equal to the last bit. The Strahler order is left out: Whitebox adds one at each cell
where a stream leaves the DEM, and `strahler_order` does not.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from hydromodpy.terrain import stream_tree
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.engine import NODATA
from hydromodpy.terrain.numpy_d8 import ENGINE

LIMITS = {"capped_breach": {"max_depth": 2.0, "max_distance": 300.0}}


@pytest.fixture(scope="module")
def reference() -> dict[str, np.ndarray]:
    with np.load(Path(__file__).with_name("whitebox_reference.npz")) as stored:
        return dict(stored)


def raster(reference, name: str, nodata: float = float(NODATA)) -> Raster:
    return Raster(reference[name], tuple(reference["transform"].tolist()), "EPSG:2154", nodata)


@pytest.mark.parametrize("method", ["fill", "breach", "capped_breach"])
def test_the_conditioned_dem(reference, method, tmp_path):
    dem = raster(reference, "dem", -99999.0)
    done = ENGINE.condition(dem, method, tmp_path, **LIMITS.get(method, {}))
    np.testing.assert_array_equal(done.values, reference[method])


def test_the_pointer_and_the_accumulation(reference, tmp_path):
    pointer = ENGINE.d8_pointer(raster(reference, "breach", -99999.0), tmp_path)
    np.testing.assert_array_equal(pointer.values, reference["pointer"])
    counts = ENGINE.accumulation(pointer, tmp_path, log=False)
    np.testing.assert_array_equal(counts.values, reference["accumulation"])


def test_the_outlet_and_its_basin(reference, tmp_path):
    pointer, counts = raster(reference, "pointer"), raster(reference, "accumulation")
    outlet, basin = ENGINE.delineate(pointer, counts, tuple(reference["asked"]), 500.0, tmp_path)
    assert outlet == tuple(reference["outlet"])
    np.testing.assert_array_equal(basin, reference["basin"])


def test_the_river_network(reference, tmp_path):
    from shapely import get_coordinates, get_num_coordinates

    pointer = raster(reference, "pointer")
    streams = ENGINE.streams(raster(reference, "accumulation"), 40.0, tmp_path)
    np.testing.assert_array_equal(streams.values, reference["streams"])
    pruned = stream_tree.remove_short_streams(pointer, streams, 500.0)
    np.testing.assert_array_equal(pruned.values, reference["pruned"])
    links = stream_tree.stream_links(pointer, pruned)
    np.testing.assert_array_equal(links.values, reference["links"])
    lines = stream_tree.streams_to_lines(pruned, pointer, False).geometry.values
    np.testing.assert_array_equal(get_num_coordinates(lines), reference["lines_n"])
    np.testing.assert_allclose(get_coordinates(lines), reference["lines_xy"], rtol=0, atol=1e-6)
