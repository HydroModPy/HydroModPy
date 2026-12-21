"""Zonal top of a cell column, as laws on a synthetic valley."""

from __future__ import annotations

import numpy as np
import pytest

from hydromodpy.grid import Grid
from hydromodpy.model import surface
from hydromodpy.model.column import DomainOptions, TopSampling, modflow_column
from hydromodpy.terrain.dem import Raster, Site
from hydromodpy.terrain.streams import LINKS_FULL

PIXEL = 10.0
SIDE = 40  # DEM pixels per side
BLOCK = 5  # DEM pixels per cell side
NCELL = SIDE // BLOCK
CHANNEL = 18  # DEM column of the thalweg, off the centre of its cells
DOMAIN = DomainOptions()
ZONAL = TopSampling(mode="zonal", spike_guard_tol_m=0.0)


def valley() -> np.ndarray:
    """A V valley dipping south, incised by 3 m along the thalweg column, with rough ground."""
    rows, cols = np.mgrid[0:SIDE, 0:SIDE]
    dem = 100.0 + 0.4 * np.abs(cols - CHANNEL) - 0.1 * rows + 0.5 * np.sin(3.0 * cols + rows)
    dem[:, CHANNEL] -= 3.0
    return dem


def site_of(dem: np.ndarray, streams: bool = True) -> Site:
    top = SIDE * PIXEL
    rasters = {}
    if streams:
        links = np.zeros(dem.shape)
        links[:, CHANNEL] = 1.0
        transform = (PIXEL, 0.0, 0.0, 0.0, -PIXEL, top)
        rasters[LINKS_FULL] = Raster(links, transform, "EPSG:2154", -32768.0)
    return Site(dem, 0.0, top, PIXEL, PIXEL, "EPSG:2154", -9999.0, None, rasters=rasters)


def square_grid(n: int, regular: bool = True) -> Grid:
    """`n` by `n` square cells over the DEM, row 0 north, as a regular grid or as polygons."""
    side = SIDE * PIXEL / n
    x, y = np.meshgrid(np.arange(n + 1) * side, SIDE * PIXEL - np.arange(n + 1) * side)
    node = np.arange((n + 1) ** 2).reshape(n + 1, n + 1)
    corners = (node[1:, :-1], node[1:, 1:], node[:-1, 1:], node[:-1, :-1])
    cells = np.stack(corners, axis=-1).reshape(-1, 4)
    vertices = np.column_stack([x.ravel(), y.ravel()])
    centres = vertices[cells].mean(axis=1)
    if regular:
        return Grid(vertices, cells, centres, engine="regular", shape=(n, n))
    return Grid(vertices, cells, centres, engine="voronoi")


def blocks(dem: np.ndarray) -> np.ndarray:
    """The pixels of each cell of the coarse grid, `(ncell, BLOCK * BLOCK)`."""
    cut = dem.reshape(NCELL, BLOCK, NCELL, BLOCK).swapaxes(1, 2)
    return cut.reshape(NCELL * NCELL, -1)


@pytest.mark.parametrize("regular", [True, False])
def test_channel_cells_take_the_lowest_channel_pixel_and_the_others_the_median(regular):
    dem = valley()
    top = modflow_column(square_grid(NCELL, regular), site_of(dem), DOMAIN, top_sampling=ZONAL).top
    channel = np.arange(NCELL * NCELL) % NCELL == CHANNEL // BLOCK
    on_thalweg = np.where(np.arange(SIDE) == CHANNEL, dem, np.inf)
    np.testing.assert_array_equal(top[channel], blocks(on_thalweg).min(axis=1)[channel])
    np.testing.assert_array_equal(top[~channel], np.median(blocks(dem), axis=1)[~channel])


@pytest.mark.parametrize("regular", [True, False])
@pytest.mark.parametrize("stat", ["mean", "median", "max", "p25"])
def test_a_zonal_top_is_never_above_the_highest_pixel_of_its_cell(regular, stat):
    dem = valley()
    sampling = TopSampling(mode="zonal", hillslope_stat=stat)
    column = modflow_column(
        square_grid(NCELL, regular), site_of(dem), DOMAIN, top_sampling=sampling
    )
    assert np.all(column.top <= blocks(dem).max(axis=1))


@pytest.mark.parametrize("regular", [True, False])
def test_the_mean_of_a_plane_is_the_plane_at_the_cell_centre(regular):
    x = (np.arange(SIDE) + 0.5) * PIXEL
    xx, yy = np.meshgrid(x, x[::-1])
    grid = square_grid(NCELL, regular)
    sampling = TopSampling(mode="zonal", hillslope_stat="mean", channel_source="none")
    site = site_of(100.0 + 0.02 * xx - 0.01 * yy, streams=False)
    column = modflow_column(grid, site, DOMAIN, top_sampling=sampling)
    plane = 100.0 + 0.02 * grid.centres[:, 0] - 0.01 * grid.centres[:, 1]
    np.testing.assert_allclose(column.top, plane, rtol=1e-12)


def test_the_centroid_mode_samples_the_dem_and_ignores_the_streams():
    dem = valley()
    site = site_of(dem)
    frame = surface.frame_of(site)
    polygons = square_grid(NCELL, regular=False)
    expected = {
        True: surface.resample_to_shape(dem, frame, NCELL, NCELL, -9999.0).ravel(),
        False: surface.sample_bilinear(dem, frame, *polygons.centres.T),
    }
    for regular, top in expected.items():
        column = modflow_column(square_grid(NCELL, regular), site, DOMAIN)
        np.testing.assert_array_equal(column.top, top)


def test_a_regular_grid_of_dem_pixels_keeps_the_dem():
    dem = valley()
    column = modflow_column(square_grid(SIDE), site_of(dem), DOMAIN, top_sampling=ZONAL)
    np.testing.assert_array_equal(column.top, dem.ravel())


def test_a_grid_of_single_pixel_cells_warns_and_keeps_the_resample():
    site = site_of(valley())
    with pytest.warns(UserWarning, match="fewer than 2 DEM pixels"):
        column = modflow_column(square_grid(32), site, DOMAIN, top_sampling=ZONAL)
    np.testing.assert_array_equal(column.top, modflow_column(square_grid(32), site, DOMAIN).top)


def test_without_a_stream_network_every_cell_is_hillslope():
    dem = valley()
    site = site_of(dem, streams=False)
    with pytest.warns(UserWarning, match="no stream network"):
        column = modflow_column(square_grid(NCELL), site, DOMAIN, top_sampling=ZONAL)
    np.testing.assert_array_equal(column.top, np.median(blocks(dem), axis=1))
