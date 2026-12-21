"""The Whitebox engine on a synthetic valley DEM, checked against the laws of flow routing.

The DEM is a 40 x 40 valley that drains south, with two pits and a no-data corner. Each
test states the law it checks: a pointer never points uphill, an accumulation equals the
upstream cell count and grows downstream, the basin of an outlet contains it and every
cell of the basin drains to it. Run this file alone, never under xdist.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from hydromodpy.errors import TerrainError
from hydromodpy.terrain import whitebox as wb
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.engine import D8_WBT, NODATA, Engine

TRANSFORM = (10.0, 0.0, 1000.0, 0.0, -10.0, 2000.0)
CRS = "EPSG:2154"
NODATA_DEM = -9999.0


def valley() -> np.ndarray:
    """A 40 x 40 valley that drains south, with two pits and a no-data corner."""
    rng = np.random.default_rng(7)
    rows, cols = np.indices((40, 40))
    z = 100 - 0.5 * rows + 0.3 * np.abs(cols - 20) + rng.random((40, 40)) * 0.05
    z[12, 20] -= 4.0  # a pit
    z[25, 8] -= 3.0  # another pit
    z = z.astype("float32")
    z[0:2, 0:3] = NODATA_DEM
    return np.where(z == NODATA_DEM, np.nan, z)


def raster(values, nodata=NODATA_DEM) -> Raster:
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


@pytest.fixture(scope="module")
def chain(tmp_path_factory):
    work = tmp_path_factory.mktemp("whitebox") / "work"
    dem = raster(valley())
    breached = wb.condition(dem, "breach", work)
    pointer = wb.d8_pointer(breached, work)
    counts = wb.accumulation(pointer, work, log=False)
    return {
        "work": work,
        "dem": dem,
        "breached": breached,
        "pointer": pointer,
        "counts": counts,
        "by_dem": wb.accumulation_of_dem(breached, work),
    }


# -- the port ------------------------------------------------------------------------------


def test_the_engine_has_the_seven_members_under_its_engine_id():
    assert isinstance(wb.ENGINE, Engine)
    assert wb.TERRAIN_ENGINES == {"whitebox_workflows": wb.ENGINE}


@pytest.mark.parametrize("method", ["fill", "breach", "capped_breach"])
def test_condition_removes_every_pit_without_lowering_any_cell(chain, method):
    options = {"max_depth": 1.5, "max_distance": 50.0} if method == "capped_breach" else {}
    done = wb.condition(chain["dem"], method, chain["work"], **options)
    inside = np.isfinite(chain["dem"].values)
    assert done.values.dtype == np.float64
    z = done.values
    padded = np.pad(np.where(np.isfinite(z), z, np.inf), 1, constant_values=np.inf)
    rows, cols = z.shape
    lowest = np.full(z.shape, np.inf)
    for dr in (-1, 0, 1):
        for dc in (-1, 0, 1):
            if dr or dc:
                lowest = np.minimum(lowest, padded[1 + dr : 1 + dr + rows, 1 + dc : 1 + dc + cols])
    # the pits are gone: a cell lower than all its neighbours may only sit on the grid
    # edge or beside a no-data cell, where the water leaves the domain
    pit = np.isfinite(z) & (lowest > z)
    finite = np.isfinite(z)
    pfin = np.pad(finite, 1, constant_values=False)
    hole = np.zeros(z.shape, bool)
    for dr in (-1, 0, 1):
        for dc in (-1, 0, 1):
            if dr or dc:
                hole |= ~pfin[1 + dr : 1 + dr + rows, 1 + dc : 1 + dc + cols]
    edge = np.zeros(z.shape, bool)
    edge[0, :] = edge[-1, :] = edge[:, 0] = edge[:, -1] = True
    assert not np.any(pit & ~edge & ~hole)
    if method == "fill":
        assert np.all(z[inside] >= chain["dem"].values[inside] - 1e-6)


def test_the_pointer_never_points_uphill_and_drains_the_pits(chain):
    pointer, z = chain["pointer"], chain["breached"].values
    assert pointer.values.dtype == np.int16
    rec = receivers(pointer)
    rows, cols = z.shape
    flat_z = np.where(np.isfinite(z), z, np.inf).ravel()
    valid = np.isfinite(z).ravel() & (pointer.values.ravel() != NODATA)
    assert np.all(flat_z[rec[valid & (rec >= 0)]] <= flat_z[valid & (rec >= 0)])
    # the two pits of the raw DEM drain after conditioning
    for pit in ((12, 20), (25, 8)):
        assert pointer.values[pit] in D8_WBT


def test_the_accumulation_equals_the_upstream_cell_count_and_grows_downstream(chain):
    pointer, counts = chain["pointer"], chain["counts"]
    assert counts.values.dtype == np.float32
    expected = upstream_count(pointer)
    valid = np.isfinite(counts.values) & (counts.values != NODATA)
    np.testing.assert_array_equal(counts.values[valid], expected[valid])
    rec = receivers(pointer)
    moved = valid.ravel() & (rec >= 0)
    assert np.all(counts.values.ravel()[rec[moved]] >= counts.values.ravel()[moved] + 1)


def test_the_accumulation_of_the_dem_peaks_at_the_outlet(chain):
    by_dem = chain["by_dem"]
    assert np.nanargmax(
        np.where(np.isfinite(by_dem.values), by_dem.values, -np.inf)
    ) == np.nanargmax(
        np.where(np.isfinite(chain["counts"].values), chain["counts"].values, -np.inf)
    )


def test_streams_are_exactly_the_cells_above_the_threshold(chain):
    threshold = 20.0
    marks = wb.streams(chain["counts"], threshold, chain["work"])
    valid = np.isfinite(chain["counts"].values) & (chain["counts"].values != NODATA)
    expected = valid & (chain["counts"].values > threshold)
    assert np.array_equal(marks.values == 1, expected)
    assert np.all(marks.values[~valid] == NODATA)


@pytest.mark.parametrize("method", ["window", "jenson"])
def test_the_basin_of_an_outlet_contains_it_and_drains_to_it(chain, method):
    outlet = (1000 + 20.5 * 10 + 7, 2000 - 37.5 * 10 + 3)
    streams = wb.streams(chain["counts"], 20.0, chain["work"]) if method == "jenson" else None
    xy, mask = wb.delineate(
        chain["pointer"], chain["counts"], outlet, 30.0, chain["work"], streams=streams
    )
    assert mask.dtype == bool and mask.any()
    assert np.hypot(xy[0] - outlet[0], xy[1] - outlet[1]) <= 30.0
    from rasterio.transform import Affine, rowcol

    row, col = rowcol(Affine(*TRANSFORM), *xy)
    assert mask[row, col]  # the basin contains its outlet
    rec = receivers(chain["pointer"])
    target = row * mask.shape[1] + col
    for cell in np.flatnonzero(mask.ravel()):
        at, steps = cell, 0
        while at != target and rec[at] >= 0 and steps <= rec.size:
            at = rec[at]
            steps += 1
        assert at == target  # every basin cell drains to the outlet


def test_mass_flux_carries_the_seed_downhill_without_loss(chain):
    z = valley()
    load = np.where(np.isfinite(z), 0.0, 0.0).astype("float32")
    load[5, 20] = 1.0
    ones = np.ones_like(load)
    flux = wb.mass_flux(
        chain["breached"],
        raster(load, -99999.0),
        raster(ones, -99999.0),
        raster(np.zeros_like(load), -99999.0),
        chain["work"],
    )
    rec = receivers(chain["pointer"])
    assert flux.values[5, 20] == pytest.approx(1.0)
    moved = np.isfinite(flux.values).ravel() & (rec >= 0) & (flux.values.ravel() > 0)
    assert np.all(flux.values.ravel()[rec[moved]] >= flux.values.ravel()[moved])


def test_trace_counts_the_seed_paths_and_grows_downstream(chain):
    seeds = np.zeros((40, 40), "float32")
    seeds[30, 10], seeds[20, 30] = 1.0, 2.0
    traced = wb.trace_downstream(chain["pointer"], raster(seeds, -99999.0), chain["work"])
    rec = receivers(chain["pointer"])
    on_path = traced.values > 0
    assert traced.values[30, 10] >= 1 and traced.values[20, 30] >= 1
    moved = on_path.ravel() & (rec >= 0)
    assert np.all(traced.values.ravel()[rec[moved]] >= traced.values.ravel()[moved])


def test_stream_lines_cover_the_stream_cells(chain):
    streams = wb.streams(chain["counts"], 20.0, chain["work"])
    lines = wb.streams_to_lines(streams, chain["pointer"], False, chain["work"])
    from shapely.geometry import Point

    assert len(lines) > 0 and str(lines.crs) == CRS
    cells = np.argwhere(streams.values == 1)
    a, _, c, _, e, f = TRANSFORM
    covered = 0
    for row, col in cells:
        centre = Point(c + (col + 0.5) * a, f + (row + 0.5) * e)
        if any(line.distance(centre) <= 10.0 for line in lines.geometry):
            covered += 1
    assert covered == len(cells)


# -- refusals ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("call", "code"),
    [
        (lambda c: wb.condition(c["dem"], "smooth", c["work"]), "E1001"),
        (lambda c: wb.condition(c["dem"], "capped_breach", c["work"]), "E1003"),
        (lambda c: wb.condition(raster(np.full((5, 5), np.nan)), "fill", c["work"]), "E1002"),
        (lambda c: wb.accumulation(c["pointer"], c["work"], "ha"), "E1001"),
        (
            lambda c: wb.delineate(c["pointer"], c["counts"], (5000.0, 5000.0), 30.0, c["work"]),
            "E1004",
        ),
        (
            lambda c: wb.delineate(
                c["pointer"],
                c["counts"],
                (1205.0, 1615.0),
                30.0,
                c["work"],
                streams=wb.streams(c["counts"], 1e9, c["work"]),
            ),
            "E1002",
        ),
    ],
)
def test_a_bad_request_is_refused_with_its_code(chain, call, code):
    with pytest.raises(TerrainError) as raised:
        call(chain)
    assert raised.value.code == code
