"""terrain: buffer rules, outline, snap window and refusals without Whitebox, one chain with it."""

from __future__ import annotations

import math

import numpy as np
import pytest
from shapely.geometry import box

from hydromodpy.errors import TerrainError
from hydromodpy.terrain import delineate, whitebox
from hydromodpy.terrain.delineate import (
    LN_FLOAT32_COLLISION_COUNT,
    buffer_distance,
    catchment_site,
    outline_of,
    snap_window_needs_counts,
)
from hydromodpy.terrain.site import CatchmentOptions

TRANSFORM = (75.0, 0.0, 1000.0, 0.0, -75.0, 2000.0)

# -- buffer_distance: (outline side in m, buff_area, resolution, expected distance in m) -----


@pytest.mark.parametrize(
    ("side", "buff_area", "resolution", "expected"),
    [
        (1000.0, "10% of sqrt(area)", 75.0, 75.0),  # 100 m, nearest multiple of 75
        (1548.0, "10% of sqrt(area)", 75.0, 150.0),  # 155 m, the example_00 catchment
        (1000.0, "10% of sqrt(area)", 10.0, 100.0),
        (1000.0, "100 m", 75.0, 75.0),
        (1000.0, "0.2 km", 75.0, 225.0),  # 200 m, 225 is closer than 150
        (1000.0, 112.5, 75.0, 75.0),  # a tie goes to the lower multiple
        (1000.0, 10.0, 75.0, 75.0),  # a bare number is metres, never below one cell
    ],
)
def test_buffer_distance_rules(side, buff_area, resolution, expected):
    assert buffer_distance(box(0, 0, side, side), buff_area, resolution) == expected


def test_buffer_distance_area_increase_adds_the_share_of_area():
    square = box(0, 0, 1000.0, 1000.0)
    distance = buffer_distance(square, "10%", 1.0)
    grown = square.buffer(distance, quad_segs=delineate.BUFFER_QUAD_SEGS).area
    assert grown / square.area == pytest.approx(1.10, abs=2e-3)


@pytest.mark.parametrize("buff_area", [0.0, -50.0, "0 m", "0% of sqrt(area)"])
def test_buffer_distance_refuses_zero_and_negative(buff_area):
    with pytest.raises(TerrainError) as info:
        buffer_distance(box(0, 0, 1000, 1000), buff_area, 75.0)
    assert info.value.code == "E1003"


# -- outline_of ---------------------------------------------------------------------------


def test_outline_of_is_the_pixel_polygon_of_the_mask():
    mask = np.zeros((5, 6), dtype=bool)
    mask[1:3, 2:5] = True  # 2 rows x 3 columns
    shape = outline_of(mask, TRANSFORM)
    assert shape.area == 6 * 75.0**2
    assert shape.bounds == (1000.0 + 2 * 75.0, 2000.0 - 3 * 75.0, 1000.0 + 5 * 75.0, 2000.0 - 75.0)


def test_outline_of_joins_cells_that_touch_by_a_side_only():
    mask = np.zeros((3, 3), dtype=bool)
    mask[0, 0] = mask[0, 1] = mask[1, 1] = True
    assert outline_of(mask, TRANSFORM).geom_type == "Polygon"


# -- snap_window_needs_counts -------------------------------------------------------------


def _accumulation(peak: float) -> np.ndarray:
    values = np.ones((20, 20), dtype=np.float32)
    values[10, 10] = peak
    return values


@pytest.mark.parametrize(
    ("peak", "outlet", "distance", "expected"),
    [
        (
            math.log(LN_FLOAT32_COLLISION_COUNT) + 0.1,
            (1000 + 10.5 * 75, 2000 - 10.5 * 75),
            75.0,
            True,
        ),
        (
            math.log(LN_FLOAT32_COLLISION_COUNT) - 0.1,
            (1000 + 10.5 * 75, 2000 - 10.5 * 75),
            75.0,
            False,
        ),
        (
            math.log(LN_FLOAT32_COLLISION_COUNT) + 0.1,
            (1000 + 2.5 * 75, 2000 - 2.5 * 75),
            75.0,
            False,
        ),
    ],
)
def test_snap_window_needs_counts(peak, outlet, distance, expected):
    assert snap_window_needs_counts(_accumulation(peak), TRANSFORM, outlet, distance) is expected


# -- refusals before Whitebox runs --------------------------------------------------------


def _write_dem(path, values):
    import rasterio
    from rasterio.transform import Affine

    profile = {
        "driver": "GTiff",
        "height": values.shape[0],
        "width": values.shape[1],
        "count": 1,
        "dtype": "float32",
        "crs": "EPSG:2154",
        "transform": Affine(*TRANSFORM),
        "nodata": -9999.0,
    }
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(values.astype("float32"), 1)
    return path


def test_catchment_site_refuses_a_missing_outlet(scratch):
    dem = _write_dem(scratch / "dem.tif", np.ones((4, 4)))
    with pytest.raises(TerrainError) as info:
        catchment_site(dem, CatchmentOptions(), "breach", scratch / "work")
    assert info.value.code == "E1003"


def test_catchment_site_refuses_an_unknown_correction(scratch):
    dem = _write_dem(scratch / "dem.tif", np.ones((4, 4)))
    options = CatchmentOptions(x_outlet=1100.0, y_outlet=1900.0)
    with pytest.raises(TerrainError) as info:
        catchment_site(dem, options, "smooth", scratch / "work")
    assert info.value.code == "E1003"


def test_whole_dem_site_is_the_dem_and_its_box(scratch):
    dem = _write_dem(scratch / "dem.tif", np.arange(12.0).reshape(3, 4))
    site = catchment_site(dem, CatchmentOptions(kind="whole_dem"), "breach", scratch / "work")
    assert site.shape == (3, 4)
    assert site.outline.bounds == (1000.0, 2000.0 - 3 * 75.0, 1000.0 + 4 * 75.0, 2000.0)
    assert site.outlet is None


# -- Whitebox on a tiny DEM ---------------------------------------------------------------


def _valley() -> np.ndarray:
    """A V valley that falls to the south, 30 x 30 cells, with a one-cell pit in the floor."""
    rows, cols = np.indices((30, 30))
    ground = 100.0 - 1.0 * rows + 2.0 * np.abs(cols - 15)
    ground[10, 15] -= 5.0
    return ground


@pytest.mark.slow
@pytest.mark.whitebox
@pytest.mark.parametrize("correction", ["breach", "fill"])
def test_catchment_site_on_a_synthetic_valley(scratch, correction):
    dem = _write_dem(scratch / "dem.tif", _valley())
    # The outlet is on the valley floor, three rows above the south edge.
    x, y = 1000.0 + 15.5 * 75.0, 2000.0 - 26.5 * 75.0
    options = CatchmentOptions(x_outlet=x, y_outlet=y, snap_dist=75.0, buff_area="75 m")
    site = catchment_site(dem, options, correction, scratch / "work")
    col = int((site.outlet[0] - 1000.0) // 75.0)
    assert col == 15
    cell = box(
        site.outlet[0] - 37.5, site.outlet[1] - 37.5, site.outlet[0] + 37.5, site.outlet[1] + 37.5
    )
    assert site.outline.buffer(1.0).contains(cell)
    xmin, ymin, xmax, ymax = site.outline.bounds
    assert site.bounds[0] == pytest.approx(max(1000.0, xmin - 75.0))
    assert site.bounds[3] == pytest.approx(min(2000.0, ymax + 75.0))
    assert site.dem.shape == (
        round((site.bounds[3] - site.bounds[1]) / 75.0),
        round((site.bounds[2] - site.bounds[0]) / 75.0),
    )


@pytest.mark.slow
@pytest.mark.whitebox
def test_fill_raises_a_pit_to_its_spill_level_and_breach_keeps_the_rest(scratch):
    pit = np.full((9, 9), 10.0)
    pit[4, 4] = 5.0
    pit += np.arange(9)[None, :] * 0.1  # a gentle tilt so the spill is on the low side
    filled = whitebox.fill(pit, TRANSFORM, -9999.0, scratch / "work")
    assert filled[4, 4] >= 10.0
    assert np.all(filled >= pit - 1e-5)
    breached = whitebox.breach(pit, TRANSFORM, -9999.0, scratch / "work")
    assert breached[0, 0] == pytest.approx(pit[0, 0], abs=1e-3)
    pointer = whitebox.d8_pointer(breached, TRANSFORM, -9999.0, scratch / "work")
    assert pointer.shape == pit.shape
    assert pointer[4, 4] in (1, 2, 4, 8, 16, 32, 64, 128)
