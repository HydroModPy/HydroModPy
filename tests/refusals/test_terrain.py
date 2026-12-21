"""Terrain refusals: one input per row with its error class and code.

The options of [geographic] are refused when the project loads (a pydantic error). The
rest is refused by `build_site` before any engine runs.
"""

from __future__ import annotations

import numpy as np
import pytest
from pydantic import ValidationError
from shapely.geometry import box

from hydromodpy.errors import ConfigError, DataError, NotFoundError, TerrainError
from hydromodpy.terrain import whitebox as wb
from hydromodpy.terrain.delineate import aggregate, build_site, crop, raw_buffer_distance
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.site import GeographicOptions

OUTLET = {"kind": "from_outlet_coord", "x_outlet": 1300.0, "y_outlet": 1700.0, "snap_dist": 75.0}
OUTLET_10 = {**OUTLET, "buff_area": "10%"}
RIVER = {"enabled": True, "threshold_area_km2": 0.1}

# ([geographic] table, a fragment of the message)
OPTION_ROWS = [
    pytest.param({}, "catchment.kind is required", id="standard_without_catchment"),
    pytest.param(
        {"catchment": {"kind": "txt", "cell_size": 25}},
        "does not match any of the expected",
        id="txt_catchment",
    ),
    pytest.param({"catchment": {"kind": "ring"}}, "does not match any of the expected", id="kind"),
    pytest.param({"catchment": OUTLET}, "buff_area", id="outlet_without_buffer"),
    pytest.param(
        {"catchment": {**OUTLET_10, "snap_dist": 0}}, "snap_dist", id="snap_distance_zero"
    ),
    pytest.param(
        {"catchment": {**OUTLET_10, "snap_method": "nearest"}}, "snap_method", id="snap_method"
    ),
    pytest.param(
        {"catchment": {**OUTLET_10, "buff_area": "0%"}},
        "percent must be > 0",
        id="buffer_zero_percent",
    ),
    pytest.param(
        {"catchment": {**OUTLET_10, "buff_area": "-5 m"}},
        "distance must be > 0",
        id="buffer_negative",
    ),
    pytest.param(
        {"catchment": {**OUTLET_10, "buff_area": " "}}, "cannot be empty", id="buffer_empty"
    ),
    pytest.param(
        {"catchment": {"kind": "dem", "dem_resolution": 0}}, "dem_resolution", id="resolution_zero"
    ),
    pytest.param(
        {"catchment": {"kind": "bbox", "xmin": 5, "xmax": 1, "ymin": 0, "ymax": 1}},
        "xmin < xmax",
        id="bbox_swapped",
    ),
    pytest.param(
        {"catchment": {"kind": "dem", "x": 1}}, "Extra inputs are not permitted", id="flat_key"
    ),
    pytest.param(
        {"catchment": {"kind": "dem"}, "enforce_streams": {"enabled": True}},
        "'enforce_streams' is not accepted any more",
        id="enforce_streams",
    ),
    pytest.param(
        {"catchment": {"kind": "dem"}, "dam_carve": {}},
        "'dam_carve' is not accepted any more",
        id="dam_carve",
    ),
    pytest.param(
        {
            "catchment": {"kind": "dem"},
            "dem_correc_type": "fill",
            "capped_breach": {"max_depth": 0.8},
        },
        "[geographic.capped_breach] is for dem_correc_type = 'capped_breach'",
        id="limits_of_another_method",
    ),
    pytest.param(
        {"catchment": {"kind": "dem"}, "dem_correc_type": "smooth"},
        "Input should be",
        id="unknown_method",
    ),
    pytest.param(
        {
            "catchment": {"kind": "dem"},
            "dem_correc_type": "capped_breach",
            "capped_breach": {"max_depth": 0},
        },
        "max_depth",
        id="capped_depth_zero",
    ),
    pytest.param(
        {"catchment": {**OUTLET_10, "snap_method": "jenson"}},
        "snap_method = 'jenson' needs the river network",
        id="jenson_without_threshold",
    ),
    pytest.param(
        {"catchment": OUTLET_10, "crossings": {"enabled": True}},
        "[geographic.crossings] enabled = true needs [geographic.river_network]",
        id="crossings_without_network",
    ),
    pytest.param(
        {"catchment": {"kind": "dem"}, "crossings": {"enabled": True}, "river_network": RIVER},
        "not kind = dem",
        id="crossings_on_a_dem_domain",
    ),
    pytest.param(
        {"catchment": OUTLET_10, "bed_regularization": {"enabled": True}},
        "[geographic.bed_regularization] enabled = true needs [geographic.river_network]",
        id="bed_without_network",
    ),
    pytest.param(
        {"catchment": {"kind": "bbox", "xmin": 0, "xmax": 1, "ymin": 0, "ymax": 1}}
        | {"bed_regularization": {"enabled": True}, "river_network": RIVER},
        "not kind = bbox",
        id="bed_on_a_bbox_domain",
    ),
    pytest.param(
        {"source_mode": "synthetic", "crossings": {"enabled": True}, "river_network": RIVER},
        "not a synthetic support",
        id="crossings_on_a_synthetic_site",
    ),
    pytest.param(
        {"source_mode": "synthetic", "synthetic": {"grid": {"length_y": 40, "ny": 2}}},
        "needs square cells",
        id="synthetic_cells_not_square",
    ),
    pytest.param(
        {
            "source_mode": "synthetic",
            "synthetic": {"topography": {"kind": "radial_island", "base_elevation": 2}},
        },
        "base_elevation",
        id="island_above_the_sea",
    ),
]


@pytest.mark.parametrize(("table", "fragment"), OPTION_ROWS)
def test_a_refused_geographic_table(table, fragment):
    with pytest.raises(ValidationError) as raised:
        GeographicOptions.model_validate(table)
    assert fragment in str(raised.value)


# -- build_site, before any engine runs -------------------------------------------------------


def _dem(**changes) -> Raster:
    values = np.linspace(100.0, 50.0, 8 * 8, dtype=np.float32).reshape(8, 8)
    base = Raster(values, (75.0, 0.0, 1000.0, 0.0, -75.0, 2000.0), "EPSG:2154", -9999.0)
    return Raster(**{**vars(base), **changes})


def _options(catchment: dict) -> GeographicOptions:
    return GeographicOptions.model_validate({"catchment": catchment})


# (DEM changes, catchment, error class, code, a fragment of the message)
BUILD_ROWS = [
    pytest.param(
        {"crs": None}, OUTLET_10, DataError, "E201", "the DEM declares no CRS", id="no_crs"
    ),
    pytest.param(
        {"crs": "EPSG:4326"},
        OUTLET_10,
        DataError,
        "E201",
        "is not projected in metres",
        id="degrees",
    ),
    pytest.param(
        {"transform": (75.0, 5.0, 1000.0, 0.0, -75.0, 2000.0)},
        OUTLET_10,
        DataError,
        "E201",
        "rotated",
        id="rotated",
    ),
    pytest.param(
        {"transform": (75.0, 0.0, 1000.0, 0.0, -50.0, 2000.0)},
        OUTLET_10,
        DataError,
        "E201",
        "not square",
        id="not_square",
    ),
    pytest.param(
        {"transform": (300.0, 0.0, 1000.0, 0.0, -300.0, 2000.0)},
        {"kind": "dem"},
        DataError,
        "E201",
        "resolution 300 m is outside",
        id="too_coarse",
    ),
    pytest.param(
        {"values": np.full((8, 8), 12000.0, dtype=np.float32)},
        {"kind": "dem"},
        DataError,
        "E201",
        "elevation range",
        id="elevations",
    ),
    pytest.param(
        {},
        {**OUTLET_10, "x_outlet": 5000.0},
        DataError,
        "E201",
        "falls outside the raster",
        id="outlet_outside",
    ),
    pytest.param(
        {"values": np.where(np.arange(64).reshape(8, 8) == 20, np.nan, 100.0).astype(np.float32)},
        {**OUTLET_10, "x_outlet": 1000.0 + 4.5 * 75.0, "y_outlet": 2000.0 - 2.5 * 75.0},
        DataError,
        "E201",
        "falls on a cell that holds no value",
        id="outlet_on_no_data",
    ),
    pytest.param(
        {},
        {"kind": "bbox", "xmin": 900, "ymin": 1500, "xmax": 1300, "ymax": 1900},
        TerrainError,
        "E1003",
        "reaches past the DEM",
        id="bbox_past_the_dem",
    ),
    pytest.param(
        {},
        {"kind": "dem", "dem_resolution": 30},
        TerrainError,
        "E1003",
        "finer than the 75 m pixel",
        id="finer_than_the_dem",
    ),
    pytest.param(
        {},
        {"kind": "from_polyg_shp", "polyg_shp_path": "missing.shp", "buff_area": "10%"},
        NotFoundError,
        "E211",
        "is not a file",
        id="polygon_file_missing",
    ),
]


@pytest.mark.parametrize(("changes", "catchment", "error", "code", "fragment"), BUILD_ROWS)
def test_a_refused_site(scratch, changes, catchment, error, code, fragment):
    options = _options(catchment)
    if catchment["kind"] == "from_polyg_shp":
        options = _options({**catchment, "polyg_shp_path": str(scratch / "missing.shp")})
    with pytest.raises(error) as raised:
        build_site(options, _dem(**changes), wb.ENGINE, scratch)
    assert raised.value.code == code
    assert fragment in str(raised.value)


def test_a_standard_site_needs_a_dem(scratch):
    with pytest.raises(ConfigError) as raised:
        build_site(_options({"kind": "dem"}), None, wb.ENGINE, scratch)
    assert raised.value.code == "E102"


def test_a_dem_state_is_raw_or_conditioned(scratch):
    with pytest.raises(TerrainError) as raised:
        build_site(_options({"kind": "dem"}), _dem(), wb.ENGINE, scratch, "burnt")
    assert raised.value.code == "E1003"


@pytest.mark.parametrize("buff_area", [0.0, "0.0 m", "0% of sqrt(area)"])
def test_a_buffer_distance_of_zero_is_refused(buff_area):
    with pytest.raises(TerrainError) as raised:
        raw_buffer_distance(box(0, 0, 1000, 1000), buff_area)
    assert raised.value.code == "E1003"


def test_crop_and_aggregate_refuse_what_the_dem_cannot_give(scratch):
    with pytest.raises(TerrainError, match="reaches past the DEM"):
        crop(_dem(), (0, 0, 10, 10), None, within=False)
    with pytest.raises(TerrainError, match="finer than the 75 m pixel"):
        aggregate(_dem(), 10.0)
