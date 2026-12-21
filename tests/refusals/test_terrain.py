"""Terrain refusals: one input per row with its error class, code and the start of its sentence.

The options of [geographic] are refused when the project loads (E101 after `load`, a pydantic
error here). The rest is refused by `build_site` before any engine runs.
"""

from __future__ import annotations

import numpy as np
import pytest
from pydantic import ValidationError
from shapely.geometry import box

from hydromodpy.errors import ConfigError, DataError, NotFoundError, TerrainError
from hydromodpy.terrain import whitebox as wb
from hydromodpy.terrain.delineate import aggregate, build_site, crop, raw_buffer_distance
from hydromodpy.terrain.dem import Raster, SyntheticSite
from hydromodpy.terrain.site import GeographicOptions

OUTLET = {"kind": "from_outlet_coord", "x_outlet": 1300.0, "y_outlet": 1700.0, "snap_dist": 75.0}
OUTLET_10 = {**OUTLET, "buff_area": "10%"}
RIVER = {"enabled": True, "threshold_area_km2": 0.1}

# (geographic table, what the message holds)
OPTION_ROWS = [
    pytest.param({}, "geographic.catchment.kind is required when", id="standard_without_catchment"),
    pytest.param(
        {"catchment": {"kind": "txt", "cell_size": 25}}, "not implemented", id="txt_catchment"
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
        "the rectangle needs xmin < xmax and ymin < ymax",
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
        "[geographic.capped_breach] sets the limits of dem_correc_type = 'capped_breach'",
        id="limits_of_another_method",
    ),
    pytest.param(
        {"catchment": {"kind": "dem"}, "dem_correc_type": "smooth"},
        "Input should be 'breach', 'fill' or 'capped_breach'",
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
        "snap_method = 'jenson' needs the river network drawn from the DEM",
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


@pytest.mark.parametrize(("table", "sentence"), OPTION_ROWS)
def test_a_refused_geographic_table(table, sentence):
    with pytest.raises(ValidationError) as raised:
        GeographicOptions.model_validate(table)
    assert sentence in str(raised.value)


def test_the_synthetic_site_keeps_the_defaults_of_the_v2():
    synthetic = SyntheticSite()
    assert synthetic.case_id == "flat20"
    grid = synthetic.grid
    assert (grid.length_x, grid.length_y, grid.nx, grid.ny) == (100.0, 1.0, 100, 1)


# -- build_site, before any engine runs ---------------------------------------------------------


def _dem(**changes) -> Raster:
    values = np.linspace(100.0, 50.0, 8 * 8, dtype=np.float32).reshape(8, 8)
    base = Raster(values, (75.0, 0.0, 1000.0, 0.0, -75.0, 2000.0), "EPSG:2154", -9999.0)
    return Raster(**{**vars(base), **changes})


def _options(catchment: dict) -> GeographicOptions:
    return GeographicOptions.model_validate({"catchment": catchment})


# (DEM changes, catchment, error class, code, start of the sentence after "HMPY.<code>: ")
BUILD_ROWS = [
    pytest.param(
        {"crs": None},
        OUTLET_10,
        DataError,
        "E201",
        "DEM header contract violated: The DEM declares no CRS.",
        id="no_crs",
    ),
    pytest.param(
        {"crs": "EPSG:4326"},
        OUTLET_10,
        DataError,
        "E201",
        "DEM header contract violated: The DEM CRS 'EPSG:4326' is not a projected CRS in metres.",
        id="degrees",
    ),
    pytest.param(
        {"transform": (75.0, 5.0, 1000.0, 0.0, -75.0, 2000.0)},
        OUTLET_10,
        DataError,
        "E201",
        "DEM header contract violated: The DEM grid is rotated",
        id="rotated",
    ),
    pytest.param(
        {"transform": (75.0, 0.0, 1000.0, 0.0, -50.0, 2000.0)},
        OUTLET_10,
        DataError,
        "E201",
        "DEM header contract violated: The DEM pixels are not square, the header reads 75 m by 50 m.",
        id="not_square",
    ),
    pytest.param(
        {"transform": (300.0, 0.0, 1000.0, 0.0, -300.0, 2000.0)},
        {"kind": "dem"},
        DataError,
        "E201",
        "DEM contract violated: The routed resolution 300 m is outside [1.0, 250.0] m.",
        id="too_coarse",
    ),
    pytest.param(
        {"values": np.full((8, 8), 12000.0, dtype=np.float32)},
        {"kind": "dem"},
        DataError,
        "E201",
        "DEM contract violated: The DEM elevation range [12000.0, 12000.0] m is outside "
        "[-500.0, 9000.0] m.",
        id="elevations",
    ),
    pytest.param(
        {},
        {**OUTLET_10, "x_outlet": 5000.0},
        DataError,
        "E201",
        "DEM contract violated: The outlet (5000.0, 1700.0) falls outside the DEM raster, "
        "which holds 8 columns and 8 rows.",
        id="outlet_outside",
    ),
    pytest.param(
        {"values": np.where(np.arange(64).reshape(8, 8) == 20, np.nan, 100.0).astype(np.float32)},
        {**OUTLET_10, "x_outlet": 1000.0 + 4.5 * 75.0, "y_outlet": 2000.0 - 2.5 * 75.0},
        DataError,
        "E201",
        "DEM contract violated: The outlet (1337.5, 1812.5) falls on a cell that holds no value.",
        id="outlet_on_no_data",
    ),
    pytest.param(
        {},
        {"kind": "bbox", "xmin": 900, "ymin": 1500, "xmax": 1300, "ymax": 1900},
        TerrainError,
        "E1003",
        "geographic.catchment: the rectangle (900, 1500, 1300, 1900) reaches past the DEM",
        id="bbox_past_the_dem",
    ),
    pytest.param(
        {},
        {"kind": "dem", "dem_resolution": 30},
        TerrainError,
        "E1003",
        "dem_resolution = 30 m is finer than the 75 m pixel of the DEM",
        id="finer_than_the_dem",
    ),
    pytest.param(
        {},
        {"kind": "from_polyg_shp", "polyg_shp_path": "missing.shp", "buff_area": "10%"},
        NotFoundError,
        "E211",
        "geographic.catchment.polyg_shp_path missing.shp is not a file",
        id="polygon_file_missing",
    ),
]


@pytest.mark.parametrize(("changes", "catchment", "error", "code", "sentence"), BUILD_ROWS)
def test_a_refused_site(scratch, changes, catchment, error, code, sentence):
    options = _options(catchment)
    if catchment["kind"] == "from_polyg_shp":
        options = _options({**catchment, "polyg_shp_path": scratch / "missing.shp"})
        sentence = sentence.replace("missing.shp", str(scratch / "missing.shp"))
    with pytest.raises(error) as raised:
        build_site(options, _dem(**changes), wb.ENGINE, scratch)
    assert raised.value.code == code
    assert str(raised.value).startswith(f"HMPY.{code}: {sentence}")


def test_a_standard_site_needs_a_dem(scratch):
    with pytest.raises(ConfigError) as raised:
        build_site(_options({"kind": "dem"}), None, wb.ENGINE, scratch)
    assert raised.value.code == "E102"
    assert str(raised.value).startswith(
        "HMPY.E102: [geographic] source_mode = 'standard' needs a DEM"
    )


def test_a_dem_state_is_raw_or_conditioned(scratch):
    with pytest.raises(TerrainError) as raised:
        build_site(_options({"kind": "dem"}), _dem(), wb.ENGINE, scratch, "burnt")
    assert str(raised.value) == "HMPY.E1003: dem_state 'burnt' is not raw or conditioned"


@pytest.mark.parametrize("buff_area", [0.0, "0.0 m", "0% of sqrt(area)"])
def test_a_buffer_distance_of_zero_is_refused(buff_area):
    with pytest.raises(TerrainError) as raised:
        raw_buffer_distance(box(0, 0, 1000, 1000), buff_area)
    assert raised.value.code == "E1003"
    assert str(raised.value).startswith("HMPY.E1003: buff_area ")


def test_crop_and_aggregate_refuse_what_the_dem_cannot_give(scratch):
    with pytest.raises(TerrainError, match="reaches past the DEM"):
        crop(_dem(), (0, 0, 10, 10), None, within=False)
    with pytest.raises(TerrainError, match="finer than the 75 m pixel"):
        aggregate(_dem(), 10.0)
