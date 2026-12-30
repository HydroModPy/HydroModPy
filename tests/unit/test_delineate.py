"""The geographic step: the buffer rules, the DEM crop and aggregation, the clips and the site.

Every kernel is checked against its law on a synthetic DEM: the buffer distance snaps to
the grid and the area increase gives the share of area, the crop keeps whole pixels, the
aggregation is the mean of the fine pixels, a clipped raster holds no value outside its
polygon, a burned line touches every cell it crosses, and the site of an outlet contains
the outlet. The site is built with the numpy engine.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from shapely.geometry import Point, box

from hydromodpy.terrain import TERRAIN_ENGINES, vectors
from hydromodpy.terrain.delineate import (
    aggregate,
    buffer_distance,
    build_site,
    capped_breach_report,
    clockwise,
    crop,
    edge_inflow,
    edge_sill,
    geographic_fields,
    geographic_tables,
    outline_of,
    raw_buffer_distance,
    synthetic_domain,
    undrained_cells,
    valid_cells,
)
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.site import SiteOptions, as_buffer

TRANSFORM = (75.0, 0.0, 1000.0, 0.0, -75.0, 2000.0)
CRS = "EPSG:2154"


def dem_7x9() -> Raster:
    """A 7 x 9 DEM with two no-data cells, on a 10 m grid."""
    values = np.array(
        [
            [-9999.0, 12.37, 18.01, 15.82, 10.94, 14.33, 14.79, 11.6, 17.35],
            [11.14, 13.91, 15.17, 14.31, 15.87, 17.38, 19.56, 12.84, 16.49],
            [16.96, 12.93, 10.01, 19.73, 12.98, 13.14, 18.92, 15.85, 14.71],
            [17.73, 10.3, 17.07, 13.74, -9999.0, 16.61, 19.31, 12.07, 16.3],
            [12.98, 17.42, 17.22, 12.19, 18.3, 16.58, 16.83, 18.2, 14.29],
            [17.59, 18.78, 11.02, 18.5, 13.94, 14.8, 11.46, 16.98, 12.92],
            [18.71, 12.75, 15.62, 14.0, 16.13, 11.97, 11.8, 17.47, -9999.0],
        ],
        dtype=np.float32,
    )
    return Raster(
        np.where(values == -9999.0, np.nan, values).astype(np.float32),
        (10.0, 0.0, 1000.0, 0.0, -10.0, 2000.0),
        CRS,
        -9999.0,
    )


# -- the buffer of the domain -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("side", "buffer", "resolution", "expected"),
    [
        (1000.0, "10 %", 75.0, 75.0),  # sqrt(1 km2) = 1 km, 10 % = 100 m, snapped to 75
        (1000.0, "10 %", 10.0, 100.0),
        (1000.0, 100.0, 75.0, 75.0),
        (1000.0, 200.0, 75.0, 225.0),  # 225 is closer to 200 than 150
        (1000.0, 0.5, 75.0, 75.0),  # never below one cell
        (1548.0, "10 %", 75.0, 150.0),  # sqrt(2.3963 km2) = 1.548 km, 10 % = 155 m, snapped to 150
    ],
)
def test_buffer_distance_snaps_the_share_of_sqrt_area_to_the_grid(
    side, buffer, resolution, expected
):
    assert buffer_distance(box(0, 0, side, side), buffer, resolution) == expected


def test_an_area_increase_gives_the_share_of_area():
    square = box(0, 0, 1000.0, 1000.0)
    distance = buffer_distance(square, "10 % of area", 1.0)
    grown = square.buffer(distance, quad_segs=16).area
    assert grown / square.area == pytest.approx(1.10, abs=2e-3)


@pytest.mark.parametrize(
    ("written", "normalized"),
    [
        ("10 %", "10 %"),
        ("10.5%", "10.5 %"),
        (" 10 % of area ", "10 % of area"),
        ("10% OF AREA", "10 % of area"),
        ("150", 150.0),
        ("0.15 km", 150.0),
        (7, 7.0),
    ],
)
def test_buffer_is_normalized_once(written, normalized):
    assert as_buffer(written) == normalized
    assert as_buffer(normalized) == normalized


# -- polygons ---------------------------------------------------------------------------------


def test_outline_of_is_the_pixel_polygon_of_the_mask():
    mask = np.zeros((5, 6), dtype=bool)
    mask[1:3, 2:5] = True
    shape = outline_of(mask, TRANSFORM)
    assert shape.area == 6 * 75.0**2
    assert shape.bounds == (1000.0 + 2 * 75.0, 2000.0 - 3 * 75.0, 1000.0 + 5 * 75.0, 2000.0 - 75.0)
    assert not shape.exterior.is_ccw


def test_outline_of_joins_cells_that_touch_by_a_side_only():
    mask = np.zeros((3, 3), dtype=bool)
    mask[0, 0] = mask[0, 1] = mask[1, 1] = True
    assert outline_of(mask, TRANSFORM).geom_type == "Polygon"


def test_clockwise_turns_the_exterior_and_the_holes_the_other_way():
    holed = box(0, 0, 10, 10).difference(box(2, 2, 4, 4))
    turned = clockwise(holed)
    assert turned.exterior.coords[0] == holed.exterior.coords[0]
    assert not turned.exterior.is_ccw
    assert all(ring.is_ccw for ring in turned.interiors)


# -- the crop, the aggregation, the undrained cells -------------------------------------------


def test_crop_moves_the_edges_out_to_whole_pixels():
    cut = crop(dem_7x9(), (1015, 1950, 1052, 1988), CRS, within=False)
    assert cut.shape == (4, 5)
    assert cut.transform == (10.0, 0.0, 1010.0, 0.0, -10.0, 1990.0)
    assert np.array_equal(cut.values, dem_7x9().values[1:5, 1:6], equal_nan=True)


def test_crop_within_cuts_a_working_box_back_to_the_dem():
    dem = dem_7x9()
    assert crop(dem, (900, 1800, 1200, 2100), None, within=True) is dem
    assert crop(dem, (1000, 1900, 1030, 2100), None, within=True).shape == (7, 3)


def test_aggregate_is_the_mean_of_the_fine_pixels_with_no_data_left_out():
    coarse = aggregate(dem_7x9(), 30.0)
    assert coarse.transform == (30.0, 0.0, 1000.0, 0.0, -30.0, 2000.0)
    fine = dem_7x9().values
    for row in range(coarse.shape[0]):
        for col in range(coarse.shape[1]):
            block = fine[row * 3 : (row + 1) * 3, col * 3 : (col + 1) * 3]
            block = block[np.isfinite(block)]
            if block.size:
                assert coarse.values[row, col] == pytest.approx(float(block.mean()), abs=1e-5)
            else:
                assert not np.isfinite(coarse.values[row, col])


@pytest.mark.parametrize(
    ("ground", "expected"),
    [
        ([[5, 5, 5, 5], [5, 3, 4, 5], [5, 4, 4, 5], [5, 5, 5, 5]], (1, 1)),  # one pit
        ([[9, 8, 7, 6, 5], [9, 4, 4, 6, 5], [9, 4, 2, 6, 5], [9, 9, 9, 9, 9]], (1, 1)),
        ([[9, 9, 9, 9], [9, 5, 5, 9], [9, 5, 5, 9], [9, 9, 9, 9]], (4, 0)),  # a plateau
    ],
)
def test_undrained_cells(ground, expected):
    values = np.array(ground, dtype=np.float64)
    assert undrained_cells(Raster(values, TRANSFORM, CRS, None)) == expected


def test_valid_cells_keeps_finite_cells_away_from_the_no_data_value():
    raster = dem_7x9()
    valid = valid_cells(raster)
    assert valid.sum() == 60
    assert not valid[0, 0] and not valid[3, 4] and not valid[6, 8]


# -- the vector and raster exchange (terrain/vectors.py) ---------------------------------------


def test_a_rasterized_line_touches_exactly_the_cells_it_crosses():
    import geopandas as gpd
    from shapely.geometry import LineString

    base = Raster(np.zeros((10, 10)), (10.0, 0.0, 1000.0, 0.0, -10.0, 2000.0), CRS, None)
    line = LineString([(1005, 1995), (1150, 1900), (1190, 1810)])
    frame = gpd.GeoDataFrame({"FID": [7]}, geometry=[line], crs=CRS)
    burned = vectors.rasterize(frame, "FID", base)
    rows, cols = np.nonzero(np.isfinite(burned.values))
    assert len(rows) > 0
    for row, col in zip(rows, cols):
        cell = box(1000 + col * 10, 2000 - (row + 1) * 10, 1000 + (col + 1) * 10, 2000 - row * 10)
        assert line.intersects(cell)  # every burned cell is crossed by the line
        assert burned.values[row, col] == 7.0
    # the burned cells are exactly the cells the line crosses
    crossed = set()
    for row in range(10):
        for col in range(10):
            cell = box(
                1000 + col * 10, 2000 - (row + 1) * 10, 1000 + (col + 1) * 10, 2000 - row * 10
            )
            if line.intersects(cell):
                crossed.add((row, col))
    assert set(zip(rows.tolist(), cols.tolist())) == crossed


def test_a_rasterized_polygon_holds_the_cells_whose_centre_it_contains():
    import geopandas as gpd

    base = Raster(np.zeros((10, 10)), (10.0, 0.0, 1000.0, 0.0, -10.0, 2000.0), CRS, None)
    polygon = box(1020, 1900, 1100, 1960)
    frame = gpd.GeoDataFrame({"FID": [3]}, geometry=[polygon], crs=CRS)
    burned = vectors.rasterize(frame, "FID", base)
    for row in range(10):
        for col in range(10):
            centre = Point(1000 + (col + 0.5) * 10, 2000 - (row + 0.5) * 10)
            assert np.isfinite(burned.values[row, col]) == polygon.contains(centre)


def test_a_clipped_raster_holds_no_value_outside_the_polygon():
    raster = dem_7x9()
    # a polygon whose edges no cell centre lies on, so inside is unambiguous
    polygon = box(1010, 1930, 1080, 1980)
    cut = vectors.clip_raster(raster, polygon, maintain_dimensions=True)
    assert cut.shape == raster.shape
    from rasterio.transform import Affine, xy

    for row in range(cut.shape[0]):
        for col in range(cut.shape[1]):
            x, y = xy(Affine(*cut.transform), row, col)
            inside = polygon.contains(Point(x, y)) and np.isfinite(raster.values[row, col])
            if inside:
                assert cut.values[row, col] == raster.values[row, col]
            else:
                assert cut.values[row, col] == cut.nodata


def test_a_clip_to_the_box_keeps_the_whole_cells_of_the_polygon_box():
    raster = dem_7x9()
    cut = vectors.clip_raster(raster, box(1010, 1930, 1080, 1980), maintain_dimensions=False)
    assert cut.transform == (10.0, 0.0, 1010.0, 0.0, -10.0, 1980.0)
    assert cut.shape == (5, 7)


def test_polygon_to_lines_gives_the_boundary_of_the_polygon():
    from shapely.geometry import MultiPolygon

    polygon = box(1080, 1700, 1330, 1950).difference(box(1100, 1720, 1200, 1800))
    lines = vectors.polygon_to_lines(polygon, CRS)
    assert len(lines) == 1
    assert lines.geometry.iloc[0].equals(polygon.boundary)  # the exterior and the hole
    multi = MultiPolygon([box(0, 0, 10, 10), box(20, 0, 30, 10)])
    lines = vectors.polygon_to_lines(multi, CRS)
    assert len(lines) == 2
    assert lines.geometry.union_all().equals(multi.boundary)


def test_clip_lines_keeps_only_what_the_polygon_holds():
    import geopandas as gpd
    from shapely.geometry import LineString

    lines = gpd.GeoDataFrame(
        geometry=[
            LineString([(1005, 1995), (1150, 1900)]),
            LineString([(1200, 1800), (1300, 1700)]),
        ],
        crs=CRS,
    )
    cut = vectors.clip_lines(lines, box(1100, 1850, 1200, 1990))
    assert len(cut) == 1
    assert str(cut.crs) == CRS
    assert cut.geometry.iloc[0].within(box(1100, 1850, 1200, 1990))


# -- the capped breach report -----------------------------------------------------------------


def test_the_capped_breach_report_measures_the_move():
    before = Raster(
        np.array([[10.0, 8.0, 10.0], [10.0, 5.0, 10.0], [10.0, 8.0, 10.0]]), TRANSFORM, CRS, None
    )
    after = before.values.copy()
    after[1, 1] = 8.0  # the pit is filled to its spill
    report = capped_breach_report(before, Raster(after, TRANSFORM, CRS, None), 1.0, 200.0)
    assert report["cells_raised"] == 1 and report["cells_lowered"] == 0
    assert report["max_raise_m"] == pytest.approx(3.0)
    assert report["max_lowering_m"] == 0.0
    assert report["max_dist_cells"] == 3  # ceil(200 / 75)
    assert report["max_cost_m"] == 1.0


# -- the site ---------------------------------------------------------------------------------


def valley_dem() -> Raster:
    """A 24 x 20 valley that drains south to one outlet cell, with one pit."""
    rows, cols = np.mgrid[0:24, 0:20]
    z = 50.0 + np.abs(cols - 10) * 1.5 + (23 - rows) * 0.8
    z[8, 10] -= 4.0
    return Raster(
        z.astype(np.float32), (25.0, 0.0, 300000.0, 0.0, -25.0, 6800600.0), "EPSG:2154", -9999.0
    )


def receivers(pointer) -> np.ndarray:
    """Flat index each cell drains to (-1 when it drains nowhere), from the pointer codes."""
    from hydromodpy.terrain.engine import D8_WBT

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


def drains_to(mask: np.ndarray, pointer, xy: tuple[float, float]) -> bool:
    """Every cell of the mask walks down the pointer to the cell of (x, y)."""
    from rasterio.transform import Affine, rowcol

    rec = receivers(pointer)
    orow, ocol = rowcol(Affine(*pointer.transform), *xy)
    target = orow * pointer.shape[1] + ocol
    for cell in np.flatnonzero(mask.ravel()):
        at, steps = cell, 0
        while at != target and rec[at] >= 0 and steps <= rec.size:
            at = rec[at]
            steps += 1
        if at != target:
            return False
    return True


def test_the_site_of_a_dem_extent_holds_the_dem_and_its_polygons(scratch):
    options = SiteOptions(terrain_engine="numpy_d8")
    site = build_site(options, valley_dem(), TERRAIN_ENGINES["numpy_d8"], scratch)
    assert site.dem.dtype == np.float64
    assert site.shape == (24, 20)
    assert site.polygons["watershed"].bounds == site.polygons["watershed_box"].bounds
    assert site.metadata["catch_def"] == "dem"
    assert site.metadata["dem_res"] == "25.0"
    assert set(site.rasters) >= {"watershed_dem", "watershed_fill", "watershed_direc"}
    assert site.conditioned is not None and site.pointer is not None


def test_the_site_of_an_outlet_contains_the_outlet(scratch):
    options = SiteOptions.model_validate(
        {
            "outlet": [300000.0 + 10.5 * 25.0, 6800600.0 - 23.5 * 25.0],
            "snap_window": 50.0,
            "buffer": "10 % of area",
            "terrain_engine": "numpy_d8",
        }
    )
    site = build_site(options, valley_dem(), TERRAIN_ENGINES["numpy_d8"], scratch)
    assert site.outlet is not None
    assert site.polygons["watershed"].contains(Point(*site.outlet))
    area = float(site.polygons["watershed"].area)
    assert area == pytest.approx(float(site.metadata["catch_area"]) * 1e6, rel=1e-9)
    # every cell of the watershed drains to the outlet: the polygon holds exactly the
    # cells whose centre it contains, and each of them walks to the outlet
    from rasterio.transform import Affine, xy

    rows, cols = site.pointer.shape
    mask = np.zeros((rows, cols), bool)
    for row in range(rows):
        for col in range(cols):
            x, y = xy(Affine(*site.pointer.transform), row, col)
            mask[row, col] = site.polygons["watershed"].contains(Point(x, y))
    assert drains_to(mask, site.pointer, site.outlet)


def slope_dem(rows: int) -> Raster:
    """The south `rows` rows of a valley 40 cells long: its crest is in the DEM only with all of them."""
    row, col = np.mgrid[0:40, 0:20]
    z = 50.0 + np.abs(col - 10) * 1.5 + (39 - np.abs(row - 4)) * 0.8 - row * 0.01
    return Raster(
        z[40 - rows :].astype(np.float32),
        (25.0, 0.0, 300000.0, 0.0, -25.0, 6800000.0 + 25.0 * rows),
        "EPSG:2154",
        -9999.0,
    )


@pytest.mark.parametrize(("rows", "cut"), [(40, False), (20, True)])
def test_a_catchment_cut_by_the_dem_names_the_side_water_comes_from(scratch, rows, cut):
    # the outlet is on the south edge in both, and an outlet there cuts nothing
    options = SiteOptions.model_validate(
        {
            "outlet": [300000.0 + 10.5 * 25.0, 6800000.0 + 12.5],
            "snap_window": 50.0,
            "buffer": "10 % of area",
            "terrain_engine": "numpy_d8",
        }
    )
    site = build_site(options, slope_dem(rows), TERRAIN_ENGINES["numpy_d8"], scratch)
    assert ("north" in site.metadata.get("catch_edge_inflow", "")) is cut
    assert "south" not in site.metadata.get("catch_edge_inflow", "")


def flat_flow(rows: list[list[float]], raw: list[list[float]] | None = None):
    """The conditioned ground, the DEM before it and the pointer of a small table."""
    from hydromodpy.terrain import numpy_d8

    ground = Raster(np.array(rows, dtype=float), TRANSFORM, CRS, None)
    before = ground if raw is None else Raster(np.array(raw, dtype=float), TRANSFORM, CRS, None)
    return ground, before, numpy_d8.d8_pointer(ground, Path())


def test_the_sill_is_the_divide_before_a_stream_that_leaves_the_dem():
    # one row: the river comes in on the left at 5.0, a pixel of 5.5 turns it back out
    ground, before, pointer = flat_flow(
        [[9, 9, 9, 9, 9], [5.0, 5.5, 4.0, 3.0, 2.0], [9, 9, 9, 9, 9]]
    )
    mask = np.zeros((3, 5), dtype=bool)
    mask[1, 1:3] = True
    outlet = (75.0 * 2.5 + 1000.0, 2000.0 - 75.0 * 1.5)
    assert edge_sill(mask, pointer, before, ground, outlet) == pytest.approx(0.5)


def test_a_river_turned_round_by_the_fill_has_no_sill():
    # the ground falls to the right, and filling it to 5 sends the water out on the left
    mask = np.zeros((3, 4), dtype=bool)
    mask[1, 2:] = True
    outlet = (75.0 * 2.5 + 1000.0, 2000.0 - 75.0 * 1.5)
    filled = [[9, 9, 9, 9], [5.0, 5.1, 5.2, 9], [9, 9, 9, 9]]
    ground, before, pointer = flat_flow(filled, [[9, 9, 9, 9], [5.0, 4.5, 4.0, 9], [9, 9, 9, 9]])
    assert edge_sill(mask, pointer, before, ground, outlet) == 0.0
    # the same outlet above the pixel its stream leaves by is an ordinary one
    ground, before, pointer = flat_flow(filled)
    assert edge_sill(mask, pointer, before, ground, outlet) > 1.0


def test_a_run_warns_once_that_its_catchment_is_cut_and_says_what_to_change(scratch):
    import rasterio
    from rasterio.transform import Affine

    from hydromodpy.call import Call
    from hydromodpy.config import from_dict
    from hydromodpy.pipeline.site import site_of

    dem = slope_dem(20)
    with rasterio.open(
        scratch / "dem.tif",
        "w",
        driver="GTiff",
        height=20,
        width=20,
        count=1,
        dtype="float32",
        crs=CRS,
        transform=Affine(*dem.transform),
        nodata=-9999.0,
    ) as file:
        file.write(dem.values, 1)
    project = from_dict(
        {
            "site": {
                "outlet": [300000.0 + 10.5 * 25.0, 6800000.0 + 12.5],
                "snap_window": 50.0,
                "buffer": "10 % of area",
                "terrain_engine": "numpy_d8",
            },
            "data": {"dem": {"sources": [{"source": "file", "path": "dem.tif"}]}},
        }
    )
    with pytest.warns(UserWarning, match="edge of the DEM.*north.*larger DEM") as said:
        site_of(project.site, project.data, Call.local(scratch))
    assert len([w for w in said if "edge of the DEM" in str(w.message)]) == 1


def test_the_inflow_of_an_edge_counts_the_cells_that_flow_inward():
    from hydromodpy.terrain.engine import NODATA

    south, north, east = 8, 128, 2
    pointer = np.array(
        [
            [NODATA, NODATA, NODATA, NODATA],  # an empty row is not the edge of the ground
            [south, south, north, south],
            [east, east, south, NODATA],
            [east, east, south, NODATA],
        ]
    )
    raster = Raster(pointer, TRANSFORM, CRS, NODATA)
    mask = pointer != NODATA
    assert edge_inflow(mask, raster) == {"north": 3, "west": 2}
    mask[:, 0] = False
    assert edge_inflow(mask, raster) == {"north": 2}
    mask[:, 1:] = False
    mask[3, 2] = True  # the outlet flows out of the DEM
    assert edge_inflow(mask, raster) == {}


def test_the_stored_fields_and_tables_of_the_geographic_step(scratch):
    options = SiteOptions(terrain_engine="numpy_d8")
    site = build_site(options, valley_dem(), TERRAIN_ENGINES["numpy_d8"], scratch)
    fields = geographic_fields(site)
    assert set(fields) == {
        "geographic/watershed_dem",
        "geographic/watershed_dem_x",
        "geographic/watershed_dem_y",
        "geographic/watershed_dem_crs",
        "geographic/watershed_fill",
        "geographic/watershed_fill_x",
        "geographic/watershed_fill_y",
        "geographic/watershed_fill_crs",
    }
    assert fields["geographic/watershed_dem"].shape == site.shape
    tables = geographic_tables(site)
    assert set(tables) == {
        "catchment",
        "catchment_box",
        "catchment_outline",
    }
    assert list(tables["catchment"].columns) == ["id", "geometry"]
    assert list(tables["catchment_box"].columns) == ["id", "geometry"]


def test_the_synthetic_domain_is_the_grid_rectangle():
    options = SiteOptions.model_validate({"synthetic": {"size": [100.0, 1.0], "cells": [100, 1]}})
    site = synthetic_domain(options)
    assert site.synthetic
    assert site.shape == (1, 100)
    assert site.rasters["watershed_dem"].values.dtype == np.float32
    assert site.dem.dtype == np.float64
    contour = site.rasters["watershed_contour"]
    assert contour.values.min() == contour.values.max() == 1.0  # a one-row grid is all outline
    assert site.metadata["catch_def"] == "synthetic"
    assert float(site.metadata["catch_area"]) == pytest.approx(100.0 * 1.0 / 1e6)


def test_the_synthetic_island_crest_sits_at_center_y():
    options = SiteOptions.model_validate(
        {
            "synthetic": {
                "size": [1000.0, 1000.0],
                "cells": [10, 10],
                "shape": "radial_island",
                "island_radius": 200.0,
                "center_x": 350.0,
                "center_y": 250.0,
            }
        }
    )
    site = synthetic_domain(options)
    row, col = np.unravel_index(np.argmax(site.dem), site.dem.shape)
    assert site.xmin + (col + 0.5) * site.dx == pytest.approx(350.0)
    assert site.ymax - (row + 0.5) * site.dy == pytest.approx(250.0)


def test_a_watershed_geojson_in_metres_without_crs_is_read_in_dem_crs_with_a_warning(scratch):
    import json

    path = scratch / "basin.geojson"
    ring = [
        [300100.0, 6800100.0],
        [300400.0, 6800100.0],
        [300400.0, 6800400.0],
        [300100.0, 6800400.0],
        [300100.0, 6800100.0],
    ]
    path.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {},
                        "geometry": {"type": "Polygon", "coordinates": [ring]},
                    }
                ],
            }
        )
    )
    options = SiteOptions.model_validate(
        {"polygon": str(path), "buffer": 50.0, "terrain_engine": "numpy_d8"}
    )
    with pytest.warns(UserWarning, match="EPSG:2154"):
        site = build_site(options, valley_dem(), TERRAIN_ENGINES["numpy_d8"], scratch)
    assert site.crs == "EPSG:2154"
    assert float(site.metadata["catch_area"]) == pytest.approx(300.0 * 300.0 / 1e6, rel=1e-9)

    import geopandas as gpd

    gpkg = scratch / "no_crs.gpkg"
    gpd.GeoDataFrame(geometry=[box(300100.0, 6800100.0, 300400.0, 6800400.0)]).to_file(gpkg)
    options_none = SiteOptions.model_validate(
        {"polygon": str(gpkg), "buffer": 50.0, "terrain_engine": "numpy_d8"}
    )
    with pytest.warns(UserWarning, match="declares no CRS"):
        site_none = build_site(options_none, valley_dem(), TERRAIN_ENGINES["numpy_d8"], scratch)
    assert site_none.crs == "EPSG:2154"
    assert float(site_none.metadata["catch_area"]) == pytest.approx(300.0 * 300.0 / 1e6, rel=1e-9)


def test_overlapping_watershed_rows_are_counted_once(scratch):
    import geopandas as gpd

    square = box(300100.0, 6800100.0, 300400.0, 6800400.0)
    path = scratch / "overlap.gpkg"
    gpd.GeoDataFrame(geometry=[square, square], crs="EPSG:2154").to_file(path)
    options = SiteOptions.model_validate(
        {"polygon": str(path), "buffer": 50.0, "terrain_engine": "numpy_d8"}
    )
    site = build_site(options, valley_dem(), TERRAIN_ENGINES["numpy_d8"], scratch)
    assert float(site.metadata["catch_area"]) == pytest.approx(square.area / 1e6, rel=1e-9)


def test_site_crs_is_kept_for_a_dem_without_crs(scratch):
    dem = valley_dem()
    untagged = Raster(dem.values, dem.transform, None, dem.nodata)
    options = SiteOptions(crs="EPSG:2154", terrain_engine="numpy_d8")
    site = build_site(options, untagged, TERRAIN_ENGINES["numpy_d8"], scratch)
    assert site.crs == "EPSG:2154"
    assert site.metadata["epsg"] == "2154"


@pytest.mark.parametrize(("state", "said"), [("conditioned", 1), ("raw", 0)])
def test_a_dem_declared_conditioned_with_a_pit_is_said(scratch, state, said, recwarn):
    options = SiteOptions(terrain_engine="numpy_d8")
    build_site(options, valley_dem(), TERRAIN_ENGINES["numpy_d8"], scratch, state)
    assert len([w for w in recwarn if "declared conditioned" in str(w.message)]) == said


CROSSED_BREACHES = [
    [4.8, 5.2, 6.3, 3.4, 5.4, 1.1, 7.4],
    [1.5, 4.4, 3.1, 1.6, 3.2, 0.0, 7.1],
    [7.3, 6.5, 6.3, 4.7, 6.6, 2.4, 1.3],
    [7.7, 6.3, 2.4, 3.9, 0.5, 6.2, 5.6],
    [5.1, 6.3, 0.2, 7.1, 0.4, 4.0, 4.5],
    [7.3, 7.2, 5.4, 3.5, 6.4, 6.2, 3.2],
    [6.8, 6.6, 4.8, 0.1, 5.1, 0.0, 7.4],
]
"""Two breach paths cross in one cell of this ground, which goes down by 3 m under max_depth = 2 m."""


@pytest.mark.parametrize(("max_depth", "said"), [(2.0, 1), (4.0, 0)])
def test_breaches_that_add_up_in_one_cell_are_said(scratch, max_depth, said, recwarn):
    dem = Raster(np.array(CROSSED_BREACHES), (25.0, 0.0, 0.0, 0.0, -25.0, 175.0), CRS, -9999.0)
    limits = {"max_depth": max_depth, "max_distance": 300.0}
    options = SiteOptions(terrain_engine="numpy_d8", conditioning="capped_breach", breach=limits)
    build_site(options, dem, TERRAIN_ENGINES["numpy_d8"], scratch)
    assert len([w for w in recwarn if "the breach lowers" in str(w.message)]) == said
