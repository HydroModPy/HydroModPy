"""The Whitebox engine on a small DEM, against what HydroModPy 2 gave, and on the example_00 oracle.

The synthetic DEM is a 40 x 40 valley with two pits and a no-data corner. Each expected value
is the sha256 (first 16 hex digits) of the bytes of the array the v2 tools wrote for the same
inputs, or the literal value when it is small. Run this file alone, never under xdist.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.errors import TerrainError
from hydromodpy.terrain import whitebox as wb
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.engine import Engine

TRANSFORM = (10.0, 0.0, 1000.0, 0.0, -10.0, 2000.0)
CRS = "EPSG:2154"
NODATA = -9999.0
ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle"
    "/cases/projects/example_00/aber_example_00"
)
REF = Path("/home/bb/.cache/hmp-frozen/74654eb1d")
V2_RUN = (
    Path.home()
    / ".cache/hmp-cible-oracle/runs/projects/example_00/projects"
    / "00_quick_test_of_wide_hydromodpy_capabilities/runs/aber_example_00/exports"
)


def digest(values) -> str:
    return hashlib.sha256(np.ascontiguousarray(values).tobytes()).hexdigest()[:16]


def digest_text(items) -> str:
    return hashlib.sha256("\n".join(items).encode()).hexdigest()[:16]


def valley() -> np.ndarray:
    rng = np.random.default_rng(7)
    rows, cols = np.indices((40, 40))
    z = 100 - 0.5 * rows + 0.3 * np.abs(cols - 20) + rng.random((40, 40)) * 0.05
    z[12, 20] -= 4.0
    z[25, 8] -= 3.0
    z = z.astype("float32")
    z[0:2, 0:3] = NODATA
    return z


def raster(values, nodata=NODATA) -> Raster:
    return Raster(values, TRANSFORM, CRS, nodata)


def on_file(r: Raster) -> np.ndarray:
    """A conditioned DEM as the v2 file holds it, NaN written back as the no-data value."""
    return np.where(np.isnan(r.values), NODATA, r.values)


@pytest.fixture(scope="module")
def chain():
    import os

    root = Path(os.environ.get("HMP_TEST_SCRATCH_ROOT", Path.home() / ".cache/hmp-test-scratch"))
    work = root / "whitebox_chain"
    z = valley()
    dem = raster(np.where(z == NODATA, np.nan, z))
    breached = wb.condition(dem, "breach", work)
    pointer = wb.d8_pointer(breached, work)
    counts = wb.accumulation(pointer, work, log=False)
    by_dem = wb.accumulation_of_dem(breached, work)
    return {
        "work": work,
        "dem": dem,
        "breached": breached,
        "pointer": pointer,
        "counts": counts,
        "by_dem": by_dem,
        "streams0": wb.extract_streams(by_dem, 20.0, True, work),
        "streams_nodata": wb.streams(by_dem, 20.0, work),
    }


# -- the port members ---------------------------------------------------------------------


def test_the_engine_has_the_seven_members_under_the_v2_engine_id():
    assert isinstance(wb.ENGINE, Engine)
    assert wb.TERRAIN_ENGINES == {"whitebox_workflows": wb.ENGINE}


@pytest.mark.parametrize(
    ("method", "options", "digest_expected"),
    [
        ("breach", {}, "33ac85fd256f8ce1"),
        ("fill", {}, "bb7d90154d0437bb"),
        ("capped_breach", {"max_depth": 1.5, "max_distance": 50.0}, "33ac85fd256f8ce1"),
    ],
)
def test_condition_gives_the_v2_dem(chain, method, options, digest_expected):
    done = wb.condition(chain["dem"], method, chain["work"], **options)
    assert done.values.dtype == np.float64
    assert np.isnan(done.values[0, 0])
    assert digest(on_file(done)) == digest_expected


def test_capped_breach_report_is_the_v2_report(chain):
    done = wb.condition(
        chain["dem"], "capped_breach", chain["work"], max_depth=1.5, max_distance=50.0
    )
    report = wb.capped_breach_report(chain["dem"], done, 1.5, 50.0)
    assert (report.cells_lowered, report.cells_raised) == (0, 2)
    assert report.max_lowering_m == pytest.approx(3.001332515850663e-11, abs=1e-15)
    assert report.max_raise_m == 3.5251464843599933
    assert (report.max_dist_cells, report.max_cost_m, report.move_threshold_m) == (5, 1.5, 0.01)


@pytest.mark.parametrize(
    ("distance", "cell", "cells"),
    [(200.0, 25.0, 8), (50.0, 10.0, 5), (1.0, 25.0, 1), (51.0, 10.0, 6)],
)
def test_breach_length_is_rounded_up_in_whole_cells(distance, cell, cells):
    assert wb.breach_length_cells(distance, cell) == cells


def test_pointer_and_accumulations_are_the_v2_arrays(chain):
    pointer, work = chain["pointer"], chain["work"]
    assert (pointer.values.dtype, pointer.nodata) == (np.int16, -32768)
    assert digest(pointer.values) == "fc0742080ff7a2ff"
    logged = wb.accumulation(pointer, work)
    assert (logged.values.dtype, logged.nodata) == (np.float32, -32768)
    assert digest(logged.values) == "d1f15abddb3c372c"
    assert digest(chain["counts"].values) == "0c9b563dc583416b"
    assert digest(wb.accumulation(pointer, work, "m2", False).values) == "6de4af34677a37d3"
    assert digest(chain["by_dem"].values) == "0c9b563dc583416b"


def test_streams_member_leaves_no_data_where_the_zero_background_leaves_zero(chain):
    assert digest(chain["streams_nodata"].values) == "2ff7bb6119cf367d"
    assert digest(chain["streams0"].values) == "f78ee27bb18c57e6"


@pytest.mark.parametrize(
    ("name", "expected"),
    [("window", [1205.0, 1615.0]), ("jenson", [1205.0, 1625.0])],
)
def test_delineate_snaps_and_cuts_the_v2_watershed(chain, name, expected):
    outlet = (1000 + 20.5 * 10 + 7, 2000 - 37.5 * 10 + 3)
    streams = chain["streams_nodata"] if name == "jenson" else None
    xy, mask = wb.delineate(
        chain["pointer"], chain["counts"], outlet, 30.0, chain["work"], streams=streams
    )
    assert list(xy) == expected
    assert mask.dtype == bool
    assert digest(mask) == {"window": "b54d673e42655b43", "jenson": "bfb078c973f9765b"}[name]


def test_mass_flux_and_trace_are_the_v2_rasters(chain):
    z = valley()
    load = np.where(np.isfinite(z) & (z > 0), 1.0, 0.0).astype("float32")
    parts = [raster(a, -99999.0) for a in (load, np.ones_like(load), np.zeros_like(load))]
    flux = wb.mass_flux(chain["breached"], *parts, chain["work"])
    assert digest(flux.values) == "b19edd05605b0f5b"
    seeds = np.zeros((40, 40), "float32")
    seeds[30, 10], seeds[20, 30] = 1, 2
    traced = wb.trace_downstream(chain["pointer"], raster(seeds, -99999.0), chain["work"])
    assert (traced.values.dtype, digest(traced.values)) == (np.int32, "3baefda08202e932")


# -- the other tools -----------------------------------------------------------------------


def test_stream_products_are_the_v2_rasters(chain):
    pointer, work = chain["pointer"], chain["work"]
    pruned = wb.remove_short_streams(pointer, chain["streams0"], 60.0, work)
    assert digest(pruned.values) == "f78ee27bb18c57e6"
    assert digest(wb.strahler_order(pointer, pruned, work).values) == "f16db67ad5b6e828"
    links = wb.stream_links(pointer, pruned, work)
    assert (links.values.dtype, digest(links.values)) == (np.int32, "f3b89fd0d6d30df8")


@pytest.mark.parametrize(
    ("all_vertices", "raw", "clipped"),
    [
        (False, "203c8a6c60bff89c", "657ae177944fcbd7"),
        (True, "cb350854e69e0cfa", "677b671d17eba1b2"),
    ],
)
def test_stream_lines_are_the_v2_lines(chain, all_vertices, raw, clipped):
    from shapely.geometry import box

    pointer, work = chain["pointer"], chain["work"]
    pruned = wb.remove_short_streams(pointer, chain["streams0"], 60.0, work)
    box_ = box(1080, 1700, 1330, 1950)
    lines = wb.streams_to_lines(pruned, pointer, all_vertices, work)
    assert lines.crs == CRS
    assert digest_text(g.wkt for g in lines.geometry) == raw
    cut = wb.streams_to_lines(pruned, pointer, all_vertices, work, clip=box_)
    assert digest_text(g.wkt for g in cut.geometry) == clipped
    after = wb.clip_lines(lines, box_, work)
    assert digest_text(g.wkt for g in after.geometry) == clipped


@pytest.mark.parametrize(
    ("keep", "shape", "expected"),
    [(False, (25, 25), "bab516f8f4e754f5"), (True, (40, 40), "e57f721600545125")],
)
def test_clip_raster_cuts_to_the_box_or_keeps_the_grid(chain, keep, shape, expected):
    from shapely.geometry import box

    cut = wb.clip_raster(chain["pointer"], box(1080, 1700, 1330, 1950), keep, chain["work"])
    assert cut.values.shape == shape
    assert digest(cut.values) == expected
    if not keep:
        assert cut.transform == (10.0, 0.0, 1080.0, 0.0, -10.0, 1950.0)


def test_rasterize_and_points_are_the_v2_rasters(chain):
    import geopandas as gpd
    from shapely import wkt
    from shapely.geometry import Point, box

    work = chain["work"]
    base = raster(np.zeros((20, 20), "float32"))
    lines = gpd.GeoDataFrame(
        {"FID": [1, 2]},
        geometry=[
            wkt.loads("LINESTRING (1005 1995, 1150 1900, 1190 1810)"),
            wkt.loads("LINESTRING (1190 1990, 1100 1850)"),
        ],
        crs=CRS,
    )
    polys = gpd.GeoDataFrame({"FID": [3]}, geometry=[box(1020, 1900, 1100, 1960)], crs=CRS)
    points = gpd.GeoDataFrame(
        {"FID": [4, 5]}, geometry=[Point(1055, 1945), Point(1105, 1905)], crs=CRS
    )
    for frame, expected in [
        (lines, "a4dc18d092c311f4"),
        (polys, "13640499fa9688d3"),
        (points, "c677fce55dc8ea45"),
    ]:
        burned = wb.rasterize(frame, "FID", base, work)
        assert (burned.values.dtype, burned.nodata) == (np.int16, -32768)
        assert digest(burned.values) == expected
    contour = wb.polygon_to_lines(box(1080, 1700, 1330, 1950), CRS, work)
    assert [g.wkt for g in contour.geometry] == [
        "LINESTRING (1330 1700, 1080 1700, 1080 1950, 1330 1950, 1330 1700)"
    ]
    assert digest(wb.rasterize(contour, None, base, work).values) == "5ca0f8e4bab49290"
    cells = wb.raster_to_points(wb.rasterize(polys, "FID", base, work), work)
    assert list(cells.columns) == ["FID", "VALUE", "geometry"]
    xy = np.array([[g.x, g.y] for g in cells.geometry])
    assert digest(xy) == "c38561c425c7fb2e"
    assert digest(cells[["FID", "VALUE"]].to_numpy(float)) == "9373064db586a493"


# -- refusals -----------------------------------------------------------------------------


def test_an_outlet_off_the_flow_grid_delineates_an_empty_catchment(chain):
    with pytest.raises(TerrainError, match=r"HMPY\.E1004: .*empty catchment") as raised:
        wb.delineate(chain["pointer"], chain["counts"], (5000.0, 5000.0), 30.0, chain["work"])
    assert raised.value.code == "E1004"


def test_a_jenson_window_without_a_stream_cell_is_refused(chain):
    nothing = wb.streams(chain["by_dem"], 1e9, chain["work"])
    with pytest.raises(TerrainError, match=r"HMPY\.E1002: no cell of the stream network"):
        wb.delineate(
            chain["pointer"],
            chain["counts"],
            (1205.0, 1615.0),
            30.0,
            chain["work"],
            streams=nothing,
        )


@pytest.mark.parametrize(
    ("call", "text"),
    [
        (lambda c: wb.condition(c["dem"], "smooth", c["work"]), "HMPY.E1001: conditioning method"),
        (
            lambda c: wb.condition(c["dem"], "capped_breach", c["work"]),
            "HMPY.E1003: capped_breach needs",
        ),
        (
            lambda c: wb.condition(raster(np.full((5, 5), np.nan)), "fill", c["work"]),
            "HMPY.E1002: the DEM holds no valid cell",
        ),
        (
            lambda c: wb.accumulation(c["pointer"], c["work"], "ha"),
            "HMPY.E1001: accumulation units",
        ),
    ],
)
def test_bad_requests_are_refused(chain, call, text):
    with pytest.raises(TerrainError, match=text.replace(".", r"\.", 1)):
        call(chain)


def test_a_geometry_collection_cannot_be_rasterized(chain):
    import geopandas as gpd
    from shapely.geometry import GeometryCollection, box

    frame = gpd.GeoDataFrame(
        {"FID": [1]}, geometry=[GeometryCollection([box(0, 0, 1, 1)])], crs=CRS
    )
    with pytest.raises(TerrainError, match=r"HMPY\.E1003: cannot rasterize a GeometryCollection"):
        wb.rasterize(frame, "FID", chain["dem"], chain["work"])


# -- example_00 --------------------------------------------------------------------------


@pytest.mark.skipif(
    not (ORACLE / "products.npz").exists() or not (REF / "examples/data/dem").exists(),
    reason="the oracle snapshot or the v2 example data is missing",
)
def test_breach_pointer_and_accumulation_equal_the_example_00_oracle(chain):
    from hydromodpy.terrain.dem import read_dem

    dem, transform, crs, nodata = read_dem(REF / "examples/data/dem/regional_dem_aber.tif")
    # The file is float32, and the dtype of the values is the dtype handed to the tool.
    source = Raster(dem.astype("float32"), transform, crs, nodata)
    products = np.load(ORACLE / "products.npz")
    breached = wb.condition(source, "breach", chain["work"])
    filled_back = np.where(np.isnan(breached.values), nodata, breached.values)
    expected = products["terrain|dem_breach|values"]
    assert filled_back.dtype == expected.dtype
    assert np.array_equal(filled_back, expected)
    pointer = wb.d8_pointer(breached, chain["work"])
    expected = products["terrain|dem_direc|values"]
    assert pointer.values.dtype == expected.dtype
    assert np.array_equal(pointer.values, expected)
    ln_counts = wb.accumulation(pointer, chain["work"])
    expected = products["terrain|dem_acc|values"]
    assert ln_counts.values.dtype == expected.dtype
    assert ln_counts.values.tobytes() == expected.tobytes()


@pytest.mark.skipif(
    not (ORACLE / "fields.npz").exists() or not (V2_RUN / "watershed_dem.tif").exists(),
    reason="the oracle snapshot or the raw v2 run folder is missing",
)
def test_rasterize_equals_the_example_00_hydrography_raster(chain):
    import geopandas as gpd
    import pandas as pd
    import rasterio

    network = gpd.read_file(V2_RUN / "hydrographic_network_reference.gpkg")
    # The v2 numbers the features when the layer has no FID column, as `numeric_raster_field`.
    network["FID"] = pd.Series(range(1, len(network) + 1), index=network.index)
    with rasterio.open(V2_RUN / "watershed_dem.tif") as src:
        base = Raster(src.read(1), tuple(src.transform)[:6], str(src.crs), src.nodata)
    burned = wb.rasterize(network, "FID", base, chain["work"])
    seen = burned.values.astype(float)
    seen[seen < 0] = np.nan
    expected = np.load(ORACLE / "fields.npz")["forcing|hydrography_streams"]
    assert np.array_equal(seen, expected, equal_nan=True)
