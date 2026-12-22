"""The seepage loads spread on the DEM and routed downstream, on a small synthetic valley.

The valley DEM falls to the south and toward its middle column, so every cell drains to
the bottom middle cell, the outlet. The mesh is a regular grid built by hand, row 0 at the
north, in three resolutions against the DEM: the same pixels, finer than the DEM and
coarser than the DEM. The laws checked on each: the spread on the DEM conserves the sum of
the per-cell values, the load routed to the outlet is the sum of the loads of the whole
catchment, and the mean concentration in the stream is the mass over the discharge.
"""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from hydromodpy.errors import TerrainError
from hydromodpy.grid import Grid
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.mass import (
    dem_cell_of_pixels,
    downstream_loads,
    spread_on_dem,
    stream_concentration,
)
from hydromodpy.terrain.numpy_d8 import ENGINE

CRS = "EPSG:2154"


def regular_mesh(xmin: float, ymax: float, dx: float, dy: float, ncol: int, nrow: int) -> Grid:
    """A regular mesh, row 0 at the north, cell (row, col) centred like a DEM pixel."""
    xs = xmin + dx * np.arange(ncol + 1)
    ys = ymax - dy * np.arange(nrow + 1)
    vertices = np.array([[x, y] for y in ys for x in xs], dtype="float64")

    def node(row: int, col: int) -> int:
        return row * (ncol + 1) + col

    cells = np.array(
        [
            [node(r, c), node(r, c + 1), node(r + 1, c + 1), node(r + 1, c)]
            for r in range(nrow)
            for c in range(ncol)
        ],
        dtype=np.int64,
    )
    centres = np.array(
        [[xmin + (c + 0.5) * dx, ymax - (r + 0.5) * dy] for r in range(nrow) for c in range(ncol)]
    )
    return Grid(vertices, cells, centres, "regular", shape=(nrow, ncol), crs=CRS)


def valley_dem(nrow: int, ncol: int, dx: float) -> Raster:
    """A valley falling to the south and to its middle column, outlet at the bottom middle."""
    rows, cols = np.meshgrid(np.arange(nrow), np.arange(ncol), indexing="ij")
    z = 20.0 - rows + 3.0 * np.abs(cols - (ncol - 1) // 2)
    transform = (dx, 0.0, 0.0, 0.0, -dx, nrow * dx)
    return Raster(z.astype("float64"), transform, CRS, -9999.0)


# The mesh has the DEM resolution: 7 columns by 5 rows of 10 m, one cell per pixel.
DEM = valley_dem(5, 7, 10.0)
MESH = regular_mesh(0.0, 50.0, 10.0, 10.0, 7, 5)
OUTLET = (4, 3)  # bottom middle cell, every path ends there


def test_each_dem_pixel_reads_its_own_mesh_cell():
    cells = dem_cell_of_pixels(MESH, DEM)
    assert cells.shape == DEM.shape
    np.testing.assert_array_equal(cells, np.arange(35).reshape(5, 7))


def test_a_pixel_outside_the_mesh_reads_minus_one():
    small = regular_mesh(0.0, 50.0, 10.0, 10.0, 2, 2)  # a 2 by 2 mesh in the north west corner
    cells = dem_cell_of_pixels(small, DEM)
    assert (cells[:2, :2] >= 0).all()
    assert (cells[2:, :] == -1).all() and (cells[:2, 2:] == -1).all()


def test_the_spread_conserves_the_sum_of_the_mesh_values(tmp_path: Path):
    values = np.arange(1.0, 36.0)  # one value per mesh cell
    filled = ENGINE.condition(DEM, "fill", tmp_path)
    loading = spread_on_dem(MESH, filled, values)
    # one cell per pixel: each pixel holds the whole value of its cell
    np.testing.assert_allclose(loading.values, values.reshape(5, 7), rtol=1e-15)
    assert loading.values.sum() == pytest.approx(values.sum(), rel=1e-15)


def test_the_mass_at_the_outlet_is_the_sum_of_the_seepage_of_its_catchment(tmp_path: Path):
    discharge = np.linspace(0.1, 1.0, 35)  # m3/s per mesh cell
    conc = np.linspace(2.0, 9.0, 35)  # mass/m3 per mesh cell
    mass = conc * discharge  # mass/s per mesh cell
    q, m = downstream_loads(MESH, DEM, ENGINE, discharge, mass, tmp_path)
    # every cell of the valley drains to the outlet, so it carries everything
    assert q.values[OUTLET] == pytest.approx(discharge.sum(), rel=1e-6)
    assert m.values[OUTLET] == pytest.approx(mass.sum(), rel=1e-6)
    # the load of each cell is its own plus everything upstream of it
    local = spread_on_dem(MESH, ENGINE.condition(DEM, "fill", tmp_path), discharge).values
    assert (q.values >= local - 1e-4).all()
    # the mean concentration at the outlet is the mass over the discharge
    mean = stream_concentration(q, m)
    assert mean.values[OUTLET] == pytest.approx(mass.sum() / discharge.sum(), rel=1e-6)
    dry = stream_concentration(
        Raster(np.zeros((2, 2)), DEM.transform, CRS, -9999.0),
        Raster(np.zeros((2, 2)), DEM.transform, CRS, -9999.0),
    )
    assert np.isnan(dry.values).all()  # no water, no concentration


# The mesh is twice finer than the DEM: 14 columns by 10 rows of 5 m on the same valley.
FINE_MESH = regular_mesh(0.0, 50.0, 5.0, 5.0, 14, 10)


def test_a_mesh_finer_than_the_dem_is_not_lost(tmp_path: Path):
    values = np.arange(1.0, 141.0)  # one value per fine mesh cell
    filled = ENGINE.condition(DEM, "fill", tmp_path)
    loading = spread_on_dem(FINE_MESH, filled, values)
    # each DEM pixel holds the sum of the four mesh cells inside it, nothing is lost
    assert loading.values.sum() == pytest.approx(values.sum(), rel=1e-12)
    expected = values.reshape(5, 2, 7, 2).sum(axis=(1, 3))
    np.testing.assert_allclose(loading.values, expected, rtol=1e-12)
    discharge = np.linspace(0.1, 1.0, 140)
    mass = np.linspace(3.0, 8.0, 140) * discharge
    q, m = downstream_loads(FINE_MESH, DEM, ENGINE, discharge, mass, tmp_path)
    assert m.values[OUTLET] == pytest.approx(mass.sum(), rel=1e-6)
    assert q.values[OUTLET] == pytest.approx(discharge.sum(), rel=1e-6)


# The mesh is twice coarser than the DEM: 4 columns by 3 rows of 20 m on a finer valley.
COARSE_DEM = valley_dem(9, 13, 10.0)
COARSE_MESH = regular_mesh(0.0, 90.0, 20.0, 20.0, 4, 3)
COARSE_OUTLET = (8, 6)  # bottom middle cell of the 9 by 13 valley


def test_a_pixel_without_elevation_takes_no_share_of_a_load():
    z = np.array(DEM.values)
    z[:, 0] = DEM.nodata  # the west column of the DEM is outside the site
    dem = Raster(z, DEM.transform, DEM.crs, DEM.nodata)
    coarse = regular_mesh(0.0, 50.0, 20.0, 50.0, 2, 1)  # the first cell covers the west column
    spread = spread_on_dem(coarse, dem, np.array([5.0, 10.0])).values
    assert np.sum(spread[:, 1:]) == pytest.approx(15.0, rel=1e-15)
    np.testing.assert_array_equal(spread[:, 0], dem.nodata)
    with pytest.raises(TerrainError) as refusal:
        spread_on_dem(MESH, dem, np.ones(MESH.n_cells))
    assert refusal.value.code == "E1002"


def test_a_mesh_cell_larger_than_a_pixel_is_split_between_its_pixels(tmp_path: Path):
    values = np.arange(1.0, 13.0)  # one value per coarse mesh cell, 12 cells
    filled = ENGINE.condition(COARSE_DEM, "fill", tmp_path)
    loading = spread_on_dem(COARSE_MESH, filled, values)
    # a coarse cell covers 2 by 2 pixels and gives each a quarter of its value
    assert loading.values[0, 0] == pytest.approx(values[0] / 4.0, rel=1e-12)
    assert loading.values.sum() == pytest.approx(values.sum(), rel=1e-12)
    discharge = np.linspace(0.2, 0.9, 12)
    mass = np.linspace(1.0, 5.0, 12) * discharge
    q, m = downstream_loads(COARSE_MESH, COARSE_DEM, ENGINE, discharge, mass, tmp_path)
    assert m.values[COARSE_OUTLET] == pytest.approx(mass.sum(), rel=1e-6)
    assert q.values[COARSE_OUTLET] == pytest.approx(discharge.sum(), rel=1e-6)


# -- the laws on random loads (property test) ----------------------------------------------


@given(  # a cell is dry or seeps at least 1e-12 m3/s: the routed rasters are float32
    discharge=st.lists(st.just(0.0) | st.floats(1e-12, 2.0), min_size=35, max_size=35),
    conc=st.lists(st.just(0.0) | st.floats(1e-6, 20.0), min_size=35, max_size=35),
)
def test_the_laws_hold_on_random_loads(discharge, conc):
    discharge = np.asarray(discharge)
    assume(discharge.sum() > 0.0)  # a dry catchment has no mean concentration to check
    with TemporaryDirectory() as folder:
        work = Path(folder)
        mass = np.asarray(conc) * discharge
        q, m = downstream_loads(MESH, DEM, ENGINE, discharge, mass, work)
        assert q.values[OUTLET] == pytest.approx(discharge.sum(), rel=1e-6)
        assert m.values[OUTLET] == pytest.approx(mass.sum(), rel=1e-6)
        mean = stream_concentration(q, m)
        assert mean.values[OUTLET] == pytest.approx(mass.sum() / discharge.sum(), rel=1e-6)


# -- refusals ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("call", "code"),
    [
        (lambda p: spread_on_dem(MESH, DEM, np.ones(34)), "E1003"),
        (lambda p: downstream_loads(MESH, DEM, ENGINE, np.ones(34), np.ones(35), p), "E1003"),
        (lambda p: downstream_loads(MESH, DEM, ENGINE, np.ones(35), np.ones(34), p), "E1003"),
        (
            lambda p: spread_on_dem(
                regular_mesh(0.0, 90.0, 10.0, 10.0, 9, 9), valley_dem(5, 7, 10.0), np.ones(81)
            ),
            "E1002",
        ),
        (
            lambda p: stream_concentration(
                Raster(np.ones((2, 2)), DEM.transform, CRS, -9999.0),
                Raster(np.ones((3, 3)), DEM.transform, CRS, -9999.0),
            ),
            "E1003",
        ),
    ],
    ids=["wrong_cell_count", "wrong_discharge", "wrong_mass", "cell_outside_dem", "shape_mismatch"],
)
def test_a_request_the_mass_module_cannot_serve_is_refused(call, code, tmp_path: Path):
    with pytest.raises(TerrainError) as raised:
        call(tmp_path)
    assert raised.value.code == code


def test_a_load_that_is_not_finite_is_refused():
    values = np.zeros(MESH.n_cells)
    values[0] = np.nan
    with pytest.raises(TerrainError, match="not finite") as caught:
        spread_on_dem(MESH, DEM, values)
    assert caught.value.code == "E1003"
