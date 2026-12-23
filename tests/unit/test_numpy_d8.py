"""The numpy_d8 terrain engine, checked against the laws of flow routing on synthetic DEMs.

The tables hold small DEMs built for the case (a ramp, a plateau pit, a hole). The
property test draws a random DEM and checks the laws on it: a pointer never points
uphill, the conditioning leaves no pit inside the domain, an accumulation equals the upstream
cell count and grows downstream, and the basin of an outlet contains it.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.engine import D8_WBT, NODATA
from hydromodpy.terrain.numpy_d8 import ENGINE, TERRAIN_ENGINES

TRANSFORM = (25.0, 0.0, 1000.0, 0.0, -25.0, 2000.0)
CRS = "EPSG:3857"

# A ramp that falls to the south, with a plateau pit in the middle and a hole.
RAMP_PIT_HOLE = np.array(
    [
        [50.0, 50.1, 49.0, 46.6, 45.8, 44.6, 44.5, 43.0, 42.6],
        [46.5, 48.3, 45.9, 45.5, 43.9, 42.7, 42.4, 41.7, 39.8],
        [45.9, 45.5, 43.3, 41.8, 42.3, 40.5, 38.5, 38.3, 37.6],
        [43.0, 41.8, 42.0, 30.0, 30.0, 30.0, 38.3, 37.6, 35.8],
        [42.4, 41.8, 39.8, 30.0, 30.0, 30.0, 36.9, 34.0, 33.5],
        [39.3, 37.6, 38.1, 37.4, 35.4, 36.1, 34.7, 33.5, 32.3],
        [38.8, 35.9, np.nan, 35.5, 32.6, 33.3, 31.8, 31.6, 29.6],
        [36.0, 35.3, 33.3, 33.5, 31.9, 31.4, 29.6, 29.9, 28.5],
    ]
)


def raster(values: np.ndarray, nodata: float | None = -9999.0) -> Raster:
    return Raster(values, TRANSFORM, CRS, nodata)


def receivers(pointer: Raster) -> np.ndarray:
    """Flat index each cell drains to (-1 when it drains nowhere), from the pointer codes."""
    codes = pointer.values
    rows, cols = codes.shape
    out = np.full(codes.shape, -1, dtype=np.int64)
    here = np.arange(rows * cols).reshape(codes.shape)
    for code, (drow, dcol) in D8_WBT.items():
        hit = codes == code
        r0, r1 = max(-drow, 0), rows - max(drow, 0)
        c0, c1 = max(-dcol, 0), cols - max(dcol, 0)
        inside = np.zeros(codes.shape, bool)
        inside[r0:r1, c0:c1] = True
        out[hit & inside] = (here + drow * cols + dcol)[hit & inside]
    return out.ravel()


def upstream_count(pointer: Raster) -> np.ndarray:
    """Number of cells that drain to each cell, itself included, by walking every path."""
    rec = receivers(pointer)
    donors = np.zeros(rec.size, dtype=np.int64)
    for cell in range(rec.size):
        at, steps = rec[cell], 0
        while at >= 0 and steps <= rec.size:
            donors[at] += 1
            at = rec[at]
            steps += 1
    return (donors + 1).reshape(pointer.shape)


def test_the_engine_is_registered_under_its_name():
    assert TERRAIN_ENGINES == {"numpy_d8": ENGINE}


def test_fill_raises_the_pit_to_its_spill_and_keeps_the_hole(tmp_path: Path):
    dem = raster(RAMP_PIT_HOLE)
    filled = ENGINE.condition(dem, "fill", tmp_path)
    assert filled.values.dtype == np.float64
    inside = np.isfinite(dem.values)
    assert np.all(filled.values[inside] >= dem.values[inside])
    assert filled.values[3, 3] > dem.values[3, 3]  # the pit is raised
    assert np.isnan(filled.values[6, 2])  # the hole stays no-data


def test_the_pointer_never_points_uphill_and_codes_the_hole_as_nodata(tmp_path: Path):
    dem = raster(RAMP_PIT_HOLE)
    pointer = ENGINE.d8_pointer(ENGINE.condition(dem, "fill", tmp_path), tmp_path)
    assert pointer.values.dtype == np.int16
    assert pointer.values[6, 2] == NODATA
    rec = receivers(pointer)
    filled = ENGINE.condition(dem, "fill", tmp_path).values
    flat_z = np.where(np.isfinite(filled), filled, np.inf).ravel()
    valid = np.isfinite(filled).ravel() & (pointer.values.ravel() != NODATA)
    moved = valid & (rec >= 0)
    assert np.all(flat_z[rec[moved]] <= flat_z[moved])


def test_the_accumulation_equals_the_upstream_cell_count(tmp_path: Path):
    dem = raster(RAMP_PIT_HOLE)
    pointer = ENGINE.d8_pointer(ENGINE.condition(dem, "fill", tmp_path), tmp_path)
    counts = ENGINE.accumulation(pointer, tmp_path, log=False)
    assert counts.values.dtype == np.float32
    valid = np.isfinite(counts.values) & (counts.values != NODATA)
    np.testing.assert_array_equal(counts.values[valid], upstream_count(pointer)[valid])
    rec = receivers(pointer)
    moved = valid.ravel() & (rec >= 0)
    assert np.all(counts.values.ravel()[rec[moved]] >= counts.values.ravel()[moved] + 1)


def test_the_accumulation_in_m2_is_the_count_times_the_cell_area(tmp_path: Path):
    dem = raster(RAMP_PIT_HOLE)
    pointer = ENGINE.d8_pointer(ENGINE.condition(dem, "fill", tmp_path), tmp_path)
    cells = ENGINE.accumulation(pointer, tmp_path, log=False).values
    area = ENGINE.accumulation(pointer, tmp_path, units="m2", log=False).values
    valid = np.isfinite(cells) & (cells != NODATA)
    np.testing.assert_allclose(area[valid], cells[valid] * 625.0, rtol=1e-6)


def test_streams_are_exactly_the_cells_above_the_threshold(tmp_path: Path):
    dem = raster(RAMP_PIT_HOLE)
    pointer = ENGINE.d8_pointer(ENGINE.condition(dem, "fill", tmp_path), tmp_path)
    counts = ENGINE.accumulation(pointer, tmp_path, log=False)
    marks = ENGINE.streams(counts, 3.0, tmp_path)
    valid = np.isfinite(counts.values) & (counts.values != NODATA)
    assert np.array_equal(marks.values == 1, valid & (counts.values > 3.0))
    assert np.all(marks.values[~valid] == NODATA)


def test_the_basin_of_an_outlet_contains_it_and_drains_to_it(tmp_path: Path):
    from rasterio.transform import Affine, rowcol

    dem = raster(RAMP_PIT_HOLE)
    pointer = ENGINE.d8_pointer(ENGINE.condition(dem, "fill", tmp_path), tmp_path)
    counts = ENGINE.accumulation(pointer, tmp_path, log=False)
    outlet = (1000.0 + 6.5 * 25.0, 2000.0 - 7.5 * 25.0)
    xy, mask = ENGINE.delineate(pointer, counts, outlet, 60.0, tmp_path)
    row, col = rowcol(Affine(*TRANSFORM), *xy)
    assert mask[row, col]
    rec = receivers(pointer)
    target = row * mask.shape[1] + col
    for cell in np.flatnonzero(mask.ravel()):
        at, steps = cell, 0
        while at != target and rec[at] >= 0 and steps <= rec.size:
            at = rec[at]
            steps += 1
        assert at == target


# -- the laws on a random DEM (property test) ----------------------------------------------


@st.composite
def dem_strategy(draw):
    rows = draw(st.integers(4, 10))
    cols = draw(st.integers(4, 10))
    z = draw(
        st.lists(
            st.lists(st.integers(0, 20), min_size=cols, max_size=cols),
            min_size=rows,
            max_size=rows,
        )
    )
    return np.array(z, dtype=np.float64)


@pytest.mark.parametrize("method", ["fill", "capped_breach"])
@settings(deadline=None)  # the first example compiles the loops
@given(z=dem_strategy())
def test_the_laws_hold_on_a_random_dem(method, z):
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as folder:
        work = Path(folder)
        dem = raster(z)
        filled = ENGINE.condition(dem, method, work, 5.0, 100.0)
        pointer = ENGINE.d8_pointer(filled, work)
        counts = ENGINE.accumulation(pointer, work, log=False)
        rec = receivers(pointer)
        flat_filled = filled.values.ravel()
        valid = np.isfinite(flat_filled)
        moved = valid & (rec >= 0)
        # the pointer never points uphill
        assert np.all(flat_filled[rec[moved]] <= flat_filled[moved])
        # the conditioning leaves no pit inside the domain: a cell lower than all its
        # neighbours may only sit on the grid edge, where the water leaves
        padded = np.pad(filled.values, 1, constant_values=np.inf)
        rows, cols = z.shape
        lowest = np.full(z.shape, np.inf)
        for dr in (-1, 0, 1):
            for dc in (-1, 0, 1):
                if dr or dc:
                    lowest = np.minimum(
                        lowest, padded[1 + dr : 1 + dr + rows, 1 + dc : 1 + dc + cols]
                    )
        edge = np.zeros(z.shape, bool)
        edge[0, :] = edge[-1, :] = edge[:, 0] = edge[:, -1] = True
        assert not np.any((lowest > filled.values) & ~edge)
        # the accumulation equals the upstream cell count
        np.testing.assert_array_equal(counts.values, upstream_count(pointer))


# -- refusals ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("call", "code"),
    [
        (lambda p: ENGINE.condition(raster(RAMP_PIT_HOLE), "smooth", p), "E1001"),
        (lambda p: ENGINE.condition(raster(RAMP_PIT_HOLE), "capped_breach", p), "E1003"),
        (lambda p: ENGINE.condition(raster(np.full((5, 5), np.nan)), "fill", p), "E1002"),
        (lambda p: ENGINE.accumulation(cycle_pointer(), p, units="ha"), "E1001"),
        (lambda p: ENGINE.accumulation(cycle_pointer(), p), "E1002"),
        (lambda p: ENGINE.streams(raster(RAMP_PIT_HOLE * 0 + 3.0), 0.0, p), "E1003"),
        (
            lambda p: ENGINE.delineate(
                small_pointer(p), small_pointer(p), (1100.0, 1900.0), 0.0, p
            ),
            "E1003",
        ),
        (
            lambda p: ENGINE.delineate(
                small_pointer(p), small_pointer(p), (5000.0, 5000.0), 50.0, p
            ),
            "E1002",
        ),
    ],
)
def test_a_request_the_engine_cannot_serve_is_refused(call, code, tmp_path: Path):
    with pytest.raises(TerrainError) as raised:
        call(tmp_path)
    assert raised.value.code == code


def small_pointer(tmp_path: Path) -> Raster:
    return ENGINE.d8_pointer(ENGINE.condition(raster(RAMP_PIT_HOLE), "fill", tmp_path), tmp_path)


def cycle_pointer() -> Raster:
    codes = np.array([[2, 32, 0]], dtype=np.int16)  # the first two cells drain to each other
    return Raster(codes, TRANSFORM, CRS, float(NODATA))
