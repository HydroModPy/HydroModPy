"""The geographic step: the buffer rules, the DEM crop and aggregation, the site of each kind.

Small kernels are tables whose values come from HydroModPy 2. The site of each kind is
compared to the oracle (example_00, cheze_valley, lake_e2e, example_04, val_calibration and
the synthetic cases) or, where no oracle case sets the option, to the sha256 of the arrays the
v2 pipeline wrote for the same inputs. Each Whitebox test needs the example data and skips
when it is missing. Run this file alone, never under xdist.
"""

from __future__ import annotations

import hashlib
import json
import tomllib
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from shapely.geometry import box

from hydromodpy.terrain import numpy_d8
from hydromodpy.terrain import whitebox as wb
from hydromodpy.terrain.delineate import (
    LN_FLOAT32_COLLISION_COUNT,
    SubBasin,
    aggregate,
    buffer_distance,
    build_site,
    clockwise,
    crop,
    geographic_fields,
    geographic_tables,
    outline_of,
    snap_window_needs_counts,
    sub_basins,
    undrained_cells,
)
from hydromodpy.terrain.dem import Raster, read_raster
from hydromodpy.terrain.site import GeographicOptions, normalize_buff_area

REF = Path("/home/bb/.cache/hmp-frozen/74654eb1d")
CASES = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases/projects"
)
ABER = REF / "examples/data/dem/regional_dem_aber.tif"
TRANSFORM = (75.0, 0.0, 1000.0, 0.0, -75.0, 2000.0)
OUTLET = {"x_outlet": 150727.164, "y_outlet": 6858066.52, "snap_dist": 100.0}

# -- buffer_distance: (outline side in m, buff_area, resolution, distance of the v2) ------------


@pytest.mark.parametrize(
    ("side", "buff_area", "resolution", "expected"),
    [
        (1000.0, "10% of sqrt(area)", 75.0, 75.0),
        (1548.0, "10% of sqrt(area)", 75.0, 150.0),  # the example_00 catchment
        (1000.0, "10% of sqrt(area)", 10.0, 100.0),
        (1000.0, "100.0 m", 75.0, 75.0),
        (1000.0, "200.0 m", 75.0, 225.0),  # 225 is closer than 150
        (1000.0, 112.5, 75.0, 1125.0),  # a bare number is 112.5 % of sqrt(area) in km, in m
        (1000.0, 10.0, 75.0, 75.0),
        (1000.0, "10%", 1.0, 25.0),
        (1000.0, "10%", 75.0, 75.0),
        (1000.0, "0.5 m", 75.0, 75.0),  # never below one cell
    ],
)
def test_buffer_distance_rules(side, buff_area, resolution, expected):
    assert buffer_distance(box(0, 0, side, side), buff_area, resolution) == expected


def test_buffer_distance_area_increase_adds_the_share_of_area():
    square = box(0, 0, 1000.0, 1000.0)
    grown = square.buffer(buffer_distance(square, "10%", 1.0), quad_segs=16).area
    assert grown / square.area == pytest.approx(1.10, abs=2e-3)


@pytest.mark.parametrize(
    ("written", "normalized"),
    [
        ("10 %", "10%"),
        ("10.5%", "10.5%"),
        (" 10% OF sqrt( area ) ", "10% of sqrt(area)"),
        ("150", "150.0 m"),
        ("0.15 km", "150.0 m"),
        (7, 7.0),
    ],
)
def test_buff_area_is_normalized_once(written, normalized):
    assert normalize_buff_area(written) == normalized
    assert normalize_buff_area(normalized) == normalized


# -- polygons ------------------------------------------------------------------------------


def test_outline_of_is_the_clockwise_pixel_polygon_of_the_mask():
    mask = np.zeros((5, 6), dtype=bool)
    mask[1:3, 2:5] = True  # 2 rows x 3 columns
    shape = outline_of(mask, TRANSFORM)
    assert shape.area == 6 * 75.0**2
    assert shape.bounds == (1000.0 + 2 * 75.0, 2000.0 - 3 * 75.0, 1000.0 + 5 * 75.0, 2000.0 - 75.0)
    assert not shape.exterior.is_ccw


def test_outline_of_joins_cells_that_touch_by_a_side_only():
    mask = np.zeros((3, 3), dtype=bool)
    mask[0, 0] = mask[0, 1] = mask[1, 1] = True
    assert outline_of(mask, TRANSFORM).geom_type == "Polygon"


def test_clockwise_keeps_the_first_vertex_and_turns_the_holes_the_other_way():
    outer = box(0, 0, 10, 10)
    holed = outer.difference(box(2, 2, 4, 4))
    turned = clockwise(holed)
    assert turned.exterior.coords[0] == holed.exterior.coords[0]
    assert not turned.exterior.is_ccw
    assert all(ring.is_ccw for ring in turned.interiors)


# -- snap_window_needs_counts --------------------------------------------------------------


def _accumulation(peak: float) -> np.ndarray:
    values = np.ones((20, 20), dtype=np.float32)
    values[10, 10] = peak
    return values


@pytest.mark.parametrize(
    ("peak", "outlet", "expected"),
    [
        (np.log(LN_FLOAT32_COLLISION_COUNT) + 0.1, (1000 + 10.5 * 75, 2000 - 10.5 * 75), True),
        (np.log(LN_FLOAT32_COLLISION_COUNT) - 0.1, (1000 + 10.5 * 75, 2000 - 10.5 * 75), False),
        (np.log(LN_FLOAT32_COLLISION_COUNT) + 0.1, (1000 + 2.5 * 75, 2000 - 2.5 * 75), False),
        (np.log(LN_FLOAT32_COLLISION_COUNT) + 0.1, (5000.0, 5000.0), False),  # off the raster
    ],
)
def test_snap_window_needs_counts(peak, outlet, expected):
    assert snap_window_needs_counts(_accumulation(peak), TRANSFORM, outlet, 75) is expected


# -- the crop, the aggregation and the undrained cells, on a 7 x 9 DEM of the v2 tests ------

DEM_7X9 = np.array(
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


def _small_dem() -> Raster:
    values = np.where(DEM_7X9 == -9999.0, np.nan, DEM_7X9).astype(np.float32)
    return Raster(values, (10.0, 0.0, 1000.0, 0.0, -10.0, 2000.0), "EPSG:2154", -9999.0)


def test_crop_moves_the_edges_out_to_the_pixel_edges():
    cut = crop(_small_dem(), (1015, 1950, 1052, 1988), "EPSG:2154", within=False)
    assert cut.shape == (4, 5)
    assert cut.transform == (10.0, 0.0, 1010.0, 0.0, -10.0, 1990.0)
    assert np.array_equal(cut.values, _small_dem().values[1:5, 1:6], equal_nan=True)


def test_crop_within_the_dem_cuts_back_a_working_box_and_returns_the_dem_when_it_holds_it():
    dem = _small_dem()
    assert crop(dem, (900, 1800, 1200, 2100), None, within=True) is dem
    cut = crop(dem, (1000, 1900, 1030, 2100), None, within=True)
    assert cut.shape == (7, 3)


def test_aggregate_is_the_mean_of_the_fine_pixels_with_no_data_left_out():
    coarse = aggregate(_small_dem(), 30.0)
    assert coarse.values.dtype == np.float32
    assert coarse.transform == (30.0, 0.0, 1000.0, 0.0, -30.0, 2000.0)
    expected = [
        [13.8125, 14.94444465637207, 15.789999961853027],
        [15.567777633666992, 15.582499504089355, 15.373332977294922],
        [15.69333267211914, 14.033332824707031, 14.635000228881836],
    ]
    assert np.array_equal(coarse.values, np.array(expected, dtype=np.float32))


@pytest.mark.parametrize(
    ("ground", "expected"),
    [
        ([[5, 5, 5, 5], [5, 3, 4, 5], [5, 4, 4, 5], [5, 5, 5, 5]], (1, 1)),
        ([[9, 8, 7, 6, 5], [9, 4, 4, 6, 5], [9, 4, 2, 6, 5], [9, 9, 9, 9, 9]], (1, 1)),
        ([[9, 9, 9, 9], [9, 5, 5, 9], [9, 5, 5, 9], [9, 9, 9, 9]], (4, 0)),  # a plateau
    ],
)
def test_undrained_cells(ground, expected):
    values = np.array(ground, dtype=np.float64)
    assert undrained_cells(Raster(values, TRANSFORM, "EPSG:2154", None)) == expected


# -- the synthetic site against the oracle ---------------------------------------------------


def _oracle_geographic(case: str) -> dict:
    return tomllib.loads((CASES / case / "config.toml").read_text())["geographic"]


def _oracle_catchment(case: str) -> dict:
    text = json.dumps(json.loads((CASES / case / "run_manifest.json").read_text()))

    def find(node):
        if isinstance(node, dict):
            if isinstance(node.get("catchment"), dict) and "catch_def" in node["catchment"]:
                return node["catchment"]
            for value in node.values():
                if (found := find(value)) is not None:
                    return found
        return None

    return find(json.loads(text))


def _same_as_oracle(site, case: str, engine: str | None = None) -> None:
    fields = np.load(CASES / case / "fields.npz")
    stored = geographic_fields(site)
    assert sorted(k.replace("/", "|") for k in stored) == sorted(
        k for k in fields.files if k.startswith("geographic|")
    )
    for key, values in stored.items():
        expected = fields[key.replace("/", "|")]
        assert values.dtype == expected.dtype, key
        assert np.array_equal(values, expected), key
    import pandas as pd

    for name, frame in geographic_tables(site, engine).items():
        table = pd.read_parquet(CASES / case / "tables" / f"{name}.parquet")
        assert list(frame.columns) == [c for c in table.columns if c != "bbox"], name
        assert list(frame.drop(columns="geometry").dtypes.astype(str)) == list(
            table.drop(columns=["geometry", "bbox"]).dtypes.astype(str)
        ), name
        assert [g.wkb for g in frame.geometry] == [bytes(g) for g in table.geometry], name
    assert site.metadata == _oracle_catchment(case)


@pytest.mark.parametrize(
    "case",
    [
        "demo_transient/demo_mf6",  # linear
        "island_nwt/nwt",  # radial island
        "regression_mesh_net/mesh_net_island_triangle",
    ],
)
def test_the_synthetic_site_is_the_oracle(case):
    if not (CASES / case / "fields.npz").exists():
        pytest.skip("oracle case missing")
    options = GeographicOptions.model_validate(_oracle_geographic(case))
    site = build_site(options, None, wb.ENGINE, Path("unused"))
    assert site.synthetic
    _same_as_oracle(site, case)


def test_the_synthetic_contour_raster_burns_the_outline_of_the_grid():
    options = GeographicOptions(source_mode="synthetic")
    site = build_site(options, None, wb.ENGINE, Path("unused"))
    contour = site.rasters["watershed_contour"]
    assert contour.values.dtype == np.float32
    assert contour.values.shape == (1, 100)
    assert contour.values.min() == contour.values.max() == 1.0  # a one-row grid is all outline
    assert site.rasters["watershed_dem"].values.dtype == np.float32
    assert site.dem.dtype == np.float64


# -- the site of a DEM against the oracle (Whitebox) ----------------------------------------------

ORACLE_SITES = [
    ("example_00/aber_example_00", ABER, None),
    ("example_00_numpy_d8/aber_example_00", ABER, "numpy_d8"),
    ("cheze_valley/cheze_valley", REF / "tests/data/sfr_cheze/dem_valley.tif", None),
    ("lake_e2e/lake_e2e", REF / "examples/data/dem/regional_dem_naizin.tif", None),
    (
        "example_04/nancon_intermittence_mf6",
        REF / "examples/data/dem/DEM_armorican_massif.tif",
        None,
    ),
    (
        "val_calibration/plain",
        Path.home()
        / ".cache/hmp-cible-oracle/runs/projects/val_calibration/basetemp/twin_heads_modflow60/basin.tif",
        None,
    ),
]


@pytest.mark.slow
@pytest.mark.whitebox
@pytest.mark.parametrize(
    ("case", "dem_path", "engine"), ORACLE_SITES, ids=[c[0] for c in ORACLE_SITES]
)
def test_the_site_of_a_dem_is_the_oracle(scratch, case, dem_path, engine):
    if not (CASES / case / "fields.npz").exists() or not dem_path.exists():
        pytest.skip("oracle case or DEM missing")
    options = GeographicOptions.model_validate(_oracle_geographic(case))
    chosen = numpy_d8.ENGINE if engine == "numpy_d8" else wb.ENGINE
    site = build_site(options, read_raster(dem_path), chosen, scratch)
    _same_as_oracle(site, case, engine)
    assert site.dem.dtype == np.float64
    assert site.dem.shape == tuple(int(site.metadata[k]) for k in ("nrow", "ncol"))


# -- the options the oracle never sets, against the v2 pipeline ---------------------------------

V2_DIGESTS = {
    "bbox": {
        "rasters": {
            "watershed_box_buff_dem": ("float32", (41, 41), "9e60e5170330"),
            "watershed_box_buff_direc": ("int16", (41, 41), "3c3a317cadbc"),
            "watershed_box_buff_fill": ("float64", (41, 41), "0abdc85c6a87"),
            "watershed_buff_dem": ("float32", (41, 41), "9e60e5170330"),
            "watershed_buff_direc": ("int16", (41, 41), "3c3a317cadbc"),
            "watershed_buff_fill": ("float64", (41, 41), "0abdc85c6a87"),
            "watershed_contour": ("int16", (41, 41), "bea58feeceae"),
            "watershed_dem": ("float32", (41, 41), "9e60e5170330"),
            "watershed_direc": ("int16", (41, 41), "3c3a317cadbc"),
            "watershed_fill": ("float64", (41, 41), "0abdc85c6a87"),
        },
        "polygons": {
            "watershed": "d23ccab2cc20",
            "watershed_box": "79bc88b0a95b",
            "watershed_box_buff": "79bc88b0a95b",
            "watershed_buff": "d23ccab2cc20",
            "watershed_contour": "a7704e8ec3d7",
        },
        "metadata": {
            "crs_proj": "EPSG:2154",
            "epsg": "2154",
            "catch_area": "9.455625",
            "dem_res": "75.0",
            "catch_def": "bbox",
            "dem_correc_type": "fill",
            "nrow": "41",
            "ncol": "41",
        },
    },
    "aggr": {
        "rasters": {
            "watershed_box_buff_dem": ("float32", (13, 19), "23ab2a23c333"),
            "watershed_box_buff_direc": ("int16", (13, 19), "2039911672b8"),
            "watershed_box_buff_fill": ("float64", (13, 19), "428e4c551b11"),
            "watershed_buff_dem": ("float32", (13, 19), "12bfc509391b"),
            "watershed_buff_direc": ("int16", (13, 19), "d6e0e630875e"),
            "watershed_buff_fill": ("float64", (13, 19), "62bddb5131f2"),
            "watershed_contour": ("int16", (13, 19), "576e2746ebbf"),
            "watershed_dem": ("float32", (13, 19), "a5c38457e6c3"),
            "watershed_direc": ("int16", (11, 17), "792eef9cb465"),
            "watershed_fill": ("float64", (11, 17), "80bce3df90d5"),
        },
        "polygons": {
            "watershed": "1df2ab55ba9c",
            "watershed_box": "b0682699bd18",
            "watershed_box_buff": "09a4c7b7b8b1",
            "watershed_buff": "d78298a7102e",
            "watershed_contour": "010a8678a3c5",
        },
        "metadata": {
            "crs_proj": "EPSG:2154",
            "epsg": "2154",
            "catch_area": "2.6775",
            "dem_res": "150.0",
            "x_outlet": "150727.164",
            "y_outlet": "6858066.52",
            "x_outlet_snapped": "150712.5",
            "y_outlet_snapped": "6858112.5",
            "outlet_snap_distance_m": "48.261716671092515",
            "catch_def": "from_outlet_coord",
            "dem_correc_type": "fill",
            "nrow": "13",
            "ncol": "19",
        },
    },
    "capped": {
        "rasters": {
            "watershed_box_buff_dem": ("float32", (32, 39), "5f28770a0057"),
            "watershed_box_buff_direc": ("int16", (32, 39), "d836d8c0e5a0"),
            "watershed_box_buff_fill": ("float64", (32, 39), "6e1d3514aad9"),
            "watershed_buff_dem": ("float32", (32, 39), "7274c7385889"),
            "watershed_buff_direc": ("int16", (32, 39), "1644ebe5a89a"),
            "watershed_buff_fill": ("float64", (32, 39), "cac4577cd14f"),
            "watershed_contour": ("int16", (32, 39), "a1d998677da7"),
            "watershed_dem": ("float32", (32, 39), "f147a332ba7c"),
            "watershed_direc": ("int16", (24, 31), "86c116c4d7a5"),
            "watershed_fill": ("float64", (24, 31), "b3e4189c403d"),
        },
        "polygons": {
            "watershed": "a968b7ea55bf",
            "watershed_box": "867205b27056",
            "watershed_box_buff": "8fee3dc598eb",
            "watershed_buff": "050944f570df",
            "watershed_contour": "4a27768a1305",
        },
        "metadata": {
            "crs_proj": "EPSG:2154",
            "epsg": "2154",
            "catch_area": "2.424375",
            "dem_res": "75.0",
            "x_outlet": "150727.164",
            "y_outlet": "6858066.52",
            "x_outlet_snapped": "150750.0",
            "y_outlet_snapped": "6858075.0",
            "outlet_snap_distance_m": "24.359665350904343",
            "catch_def": "from_outlet_coord",
            "dem_correc_type": "capped_breach",
            "capped_breach_max_depth_m": "1.0",
            "capped_breach_max_distance_m": "300.0",
            "capped_breach_realised_cells_lowered": "652",
            "capped_breach_realised_cells_raised": "6056",
            "capped_breach_realised_max_lowering_m": "0.9400005342716184",
            "capped_breach_realised_max_raise_m": "87.000000000321",
            "capped_breach_realised_max_dist_cells": "4",
            "capped_breach_realised_max_cost_m": "1.0",
            "capped_breach_realised_move_threshold_m": "0.01",
            "nrow": "32",
            "ncol": "39",
        },
    },
    "jenson": {
        "rasters": {
            "watershed_box_buff_dem": ("float32", (28, 35), "a2346b6aa3f2"),
            "watershed_box_buff_direc": ("int16", (28, 35), "f53f088297ba"),
            "watershed_box_buff_fill": ("float64", (28, 35), "9b616d7acc7b"),
            "watershed_buff_dem": ("float32", (28, 35), "506e03cd5d52"),
            "watershed_buff_direc": ("int16", (28, 35), "fc5c0a4f0917"),
            "watershed_buff_fill": ("float64", (28, 35), "cf7b6ed94165"),
            "watershed_contour": ("int16", (28, 35), "89ff74897315"),
            "watershed_dem": ("float32", (28, 35), "35e697fe70dd"),
            "watershed_direc": ("int16", (24, 31), "86c116c4d7a5"),
            "watershed_fill": ("float64", (24, 31), "a5e82d47c323"),
        },
        "polygons": {
            "watershed": "a968b7ea55bf",
            "watershed_box": "867205b27056",
            "watershed_box_buff": "86650c608ed1",
            "watershed_buff": "80d6be2978e3",
            "watershed_contour": "4a27768a1305",
        },
        "metadata": {
            "crs_proj": "EPSG:2154",
            "epsg": "2154",
            "catch_area": "2.424375",
            "dem_res": "75.0",
            "x_outlet": "150727.164",
            "y_outlet": "6858066.52",
            "x_outlet_snapped": "150750.0",
            "y_outlet_snapped": "6858075.0",
            "outlet_snap_distance_m": "24.359665350904343",
            "catch_def": "from_outlet_coord",
            "dem_correc_type": "fill",
            "nrow": "28",
            "ncol": "35",
        },
    },
    "cond": {
        "rasters": {
            "watershed_box_buff_dem": ("float64", (26, 33), "c2a26435243d"),
            "watershed_box_buff_direc": ("int16", (26, 33), "471a23dd45dc"),
            "watershed_box_buff_fill": ("float64", (26, 33), "c2a26435243d"),
            "watershed_buff_dem": ("float64", (26, 33), "deb805819196"),
            "watershed_buff_direc": ("int16", (26, 33), "a12784044777"),
            "watershed_buff_fill": ("float64", (26, 33), "70a7d682de72"),
            "watershed_contour": ("int16", (26, 33), "c212007f9be2"),
            "watershed_dem": ("float64", (26, 33), "ead062c6dcdd"),
            "watershed_direc": ("int16", (24, 31), "579133752e17"),
            "watershed_fill": ("float64", (24, 31), "aa7fd964b798"),
        },
        "polygons": {
            "watershed": "0ef15e3e20c6",
            "watershed_box": "867205b27056",
            "watershed_box_buff": "aefaf3edf0a3",
            "watershed_buff": "af643851d2d7",
            "watershed_contour": "36b76eadf701",
        },
        "metadata": {
            "crs_proj": "EPSG:2154",
            "epsg": "2154",
            "catch_area": "2.39625",
            "dem_res": "75.0",
            "x_outlet": "150727.164",
            "y_outlet": "6858066.52",
            "x_outlet_snapped": "150750.0",
            "y_outlet_snapped": "6858075.0",
            "outlet_snap_distance_m": "24.359665350904343",
            "catch_def": "from_outlet_coord",
            "dem_correc_type": "fill",
            "dem_cells_without_descent": "8",
            "dem_strict_pits": "2",
            "nrow": "26",
            "ncol": "33",
        },
    },
    "poly": {
        "rasters": {
            "watershed_box_buff_dem": ("float32", (28, 35), "a2346b6aa3f2"),
            "watershed_box_buff_direc": ("int16", (28, 35), "f53f088297ba"),
            "watershed_box_buff_fill": ("float64", (28, 35), "c60004bd24b1"),
            "watershed_buff_dem": ("float32", (28, 35), "d53740f8c5ff"),
            "watershed_buff_direc": ("int16", (28, 35), "8875b13a3dbf"),
            "watershed_buff_fill": ("float64", (28, 35), "3daf581b2f6c"),
            "watershed_contour": ("int16", (28, 35), "46c5c1fcf3be"),
            "watershed_dem": ("float32", (28, 35), "3b862bb0738b"),
            "watershed_direc": ("int16", (24, 31), "579133752e17"),
            "watershed_fill": ("float64", (24, 31), "c3ad4debd7cc"),
        },
        "polygons": {
            "watershed": "0ef15e3e20c6",
            "watershed_box": "867205b27056",
            "watershed_box_buff": "86650c608ed1",
            "watershed_buff": "7c2ce5cc7f42",
            "watershed_contour": "36b76eadf701",
        },
        "metadata": {
            "crs_proj": "EPSG:2154",
            "epsg": "2154",
            "catch_area": "2.39625",
            "dem_res": "75.0",
            "catch_def": "from_polyg_shp",
            "dem_correc_type": "fill",
            "nrow": "28",
            "ncol": "35",
        },
    },
}


def _digest(array: np.ndarray) -> str:
    return hashlib.sha256(array.tobytes()).hexdigest()[:12]


def _same_as_v2(site, label: str) -> None:
    expected = V2_DIGESTS[label]
    got = {
        name: (str(r.values.dtype), r.values.shape, _digest(r.values))
        for name, r in site.rasters.items()
    }
    assert got == expected["rasters"]
    polygons = {
        name: hashlib.sha256(site.polygons[name].wkb).hexdigest()[:12]
        for name in expected["polygons"]
    }
    assert polygons == expected["polygons"]
    assert site.metadata == expected["metadata"]


def _options(catchment: dict, **sections) -> GeographicOptions:
    return GeographicOptions.model_validate(
        {"crs_project": "EPSG:2154", "catchment": catchment, **sections}
    )


V2_SITES = {
    "bbox": (
        {"kind": "bbox", "xmin": 151000, "ymin": 6857000, "xmax": 154000, "ymax": 6860000},
        {},
    ),
    "aggr": (
        {
            "kind": "from_outlet_coord",
            **OUTLET,
            "snap_dist": 150.0,
            "buff_area": "10%",
            "dem_resolution": 150,
        },
        {"dem_correc_type": "fill"},
    ),
    "capped": (
        {"kind": "from_outlet_coord", **OUTLET, "buff_area": "300 m"},
        {
            "dem_correc_type": "capped_breach",
            "capped_breach": {"max_depth": 1.0, "max_distance": 300},
        },
    ),
    "jenson": (
        {
            "kind": "from_outlet_coord",
            **OUTLET,
            "snap_dist": 300.0,
            "snap_method": "jenson",
            "buff_area": 10,
        },
        {"dem_correc_type": "fill", "river_network": {"enabled": True, "threshold_area_km2": 0.05}},
    ),
}


@pytest.mark.slow
@pytest.mark.whitebox
@pytest.mark.parametrize("label", sorted(V2_SITES))
def test_the_options_of_the_v2_give_its_rasters_polygons_and_metadata(scratch, label):
    if not ABER.exists():
        pytest.skip("example data missing")
    catchment, sections = V2_SITES[label]
    site = build_site(_options(catchment, **sections), read_raster(ABER), wb.ENGINE, scratch)
    _same_as_v2(site, label)


@pytest.mark.slow
@pytest.mark.whitebox
def test_a_dem_declared_conditioned_is_not_conditioned_again(scratch):
    if not ABER.exists():
        pytest.skip("example data missing")
    dem = read_raster(ABER)
    drained = wb.condition(dem, "breach", scratch / "a")
    catchment = {"kind": "from_outlet_coord", **OUTLET, "buff_area": "10%"}
    site = build_site(_options(catchment), drained, wb.ENGINE, scratch / "b", "conditioned")
    _same_as_v2(site, "cond")
    assert site.metadata["dem_cells_without_descent"] == "8"


@pytest.mark.slow
@pytest.mark.whitebox
def test_a_polygon_file_gives_the_watershed_and_cuts_the_dem_to_its_box(scratch):
    import geopandas as gpd
    import pandas as pd
    import shapely

    if not ABER.exists() or not (CASES / "example_00/aber_example_00/tables").exists():
        pytest.skip("example data or oracle missing")
    table = pd.read_parquet(
        CASES / "example_00/aber_example_00/tables/geographic_watershed.parquet"
    )
    path = scratch / "watershed.shp"
    gpd.GeoDataFrame(geometry=[shapely.from_wkb(table.geometry.iloc[0])], crs="EPSG:2154").to_file(
        path
    )
    catchment = {
        "kind": "from_polyg_shp",
        "polyg_shp_path": str(path),
        "buff_area": "10% of sqrt(area)",
    }
    site = build_site(_options(catchment), read_raster(ABER), wb.ENGINE, scratch / "work")
    _same_as_v2(site, "poly")
    assert site.outlet is None
    assert site.dem.shape[0] < 682  # the routing read the domain box, not the whole DEM


@pytest.mark.slow
@pytest.mark.whitebox
def test_sub_basins_are_the_catchments_of_the_v2_extraction(scratch):
    if not ABER.exists():
        pytest.skip("example data missing")
    catchment = {"kind": "from_outlet_coord", **OUTLET, "buff_area": "10% of sqrt(area)"}
    site = build_site(
        _options(catchment, dem_correc_type="breach"), read_raster(ABER), wb.ENGINE, scratch
    )
    (found,) = sub_basins(site, {"up": (152032.0, 6858289.0)}, 100.0, wb.ENGINE, scratch)
    assert isinstance(found, SubBasin)
    assert found.outlet == (152025.0, 6858300.0)
    assert hashlib.sha256(found.polygon.wkb).hexdigest()[:12] == "e9395e371425"
    assert hashlib.sha256(found.contour.wkb).hexdigest()[:12] == "5ef96e48a1c0"
    assert _digest(found.dem.values) == "2ea499390942"
    assert found.dem.transform == (75.0, 0.0, 150562.5, 0.0, -75.0, 6858862.5)
    assert replace(found, name="x").name == "x"


def test_read_raster_keeps_the_dtype_of_the_file_and_puts_nan_on_no_data():
    if not ABER.exists():
        pytest.skip("example data missing")
    dem = read_raster(ABER)
    assert dem.values.dtype == np.float32
    assert dem.nodata == -99999.0
    assert dem.crs == "EPSG:2154"
    assert dem.transform == (75.0, 0.0, 121537.5, 0.0, -75.0, 6875887.5)
    assert np.isnan(dem.values).any() and not (dem.values == dem.nodata).any()
