"""Terrain refusals: one input per row with its error class and code.

The options of [site] are refused when the project loads (a pydantic error). The
rest is refused by `build_site` before any engine runs.
"""

from __future__ import annotations

import numpy as np
import pytest
from pydantic import ValidationError
from shapely.geometry import box

from hydromodpy.errors import ConfigError, DataError, NotFoundError, TerrainError
from hydromodpy.terrain import TERRAIN_ENGINES
from hydromodpy.terrain.delineate import aggregate, build_site, crop, raw_buffer_distance
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.site import SiteOptions

OUTLET = {"outlet": [1300.0, 1700.0], "snap_window": 75.0}
OUTLET_10 = {**OUTLET, "buffer": "10 % of area"}
STREAMS = {"threshold": "0.1 km2"}

# ([site] table, a fragment of the message)
OPTION_ROWS = [
    pytest.param({"outlet": [1, 2], "bbox": [0, 0, 1, 1]}, "say the same thing", id="two_ways"),
    pytest.param(
        {"outlet": [1, 2], "polygon": "a.shp"}, "say the same thing", id="outlet_and_polygon"
    ),
    pytest.param(
        {"outlet": [1, 2], "synthetic": {"size": [10, 10], "cells": [2, 2]}},
        "say the same thing",
        id="outlet_and_synthetic",
    ),
    pytest.param({"outlet": [1, 2]}, "outlet needs snap_window", id="outlet_without_window"),
    pytest.param(
        {"outlet": [1, 2], "snap_window": 75.0},
        "needs snap_window and buffer",
        id="outlet_without_buffer",
    ),
    pytest.param({"polygon": "a.shp"}, "polygon needs buffer", id="polygon_without_buffer"),
    pytest.param(
        {"bbox": [1000, 1400, 1600, 2000], "buffer": "2 km"},
        "buffer goes with outlet, not with bbox",
        id="buffer_on_a_bbox",
    ),
    pytest.param({**OUTLET_10, "snap_window": 0}, "snap_window", id="snap_window_zero"),
    pytest.param({**OUTLET_10, "snap_to": "nearest"}, "snap_to", id="snap_to_value"),
    pytest.param({**OUTLET_10, "buffer": "0 %"}, "percent must be > 0", id="buffer_zero_percent"),
    pytest.param({**OUTLET_10, "buffer": "-5 m"}, "distance must be > 0", id="buffer_negative"),
    pytest.param({**OUTLET_10, "buffer": " "}, "cannot be empty", id="buffer_empty"),
    pytest.param({"resolution": 0}, "resolution", id="resolution_zero"),
    pytest.param({"bbox": [5, 0, 1, 1]}, "xmin < xmax", id="bbox_swapped"),
    pytest.param({"x": 1}, "Extra inputs are not permitted", id="unknown_key"),
    pytest.param(
        {"enforce_streams": {"enabled": True}},
        "'enforce_streams' is not accepted any more",
        id="enforce_streams",
    ),
    pytest.param({"dam_carve": {}}, "'dam_carve' is not accepted any more", id="dam_carve"),
    pytest.param({"conditioning": "smooth"}, "Input should be", id="unknown_conditioning"),
    pytest.param(
        {"conditioning": "capped_breach", "breach": {"max_depth": 0}},
        "max_depth",
        id="capped_depth_zero",
    ),
    pytest.param({"breach": {"max_depth": 1.0}}, "capped_breach", id="breach_without_capped"),
    pytest.param(
        {**OUTLET_10, "streams": STREAMS, "lakes": True},
        "lakes needs crossings or bed",
        id="lakes_without_a_correction",
    ),
    pytest.param(
        {**OUTLET_10, "snap_to": "nearest_stream"},
        "needs the river network",
        id="nearest_stream_without_streams",
    ),
    pytest.param(
        {**OUTLET_10, "crossings": {}},
        "crossings needs streams",
        id="crossings_without_streams",
    ),
    pytest.param(
        {"crossings": {}, "streams": STREAMS},
        "needs outlet or polygon",
        id="crossings_on_the_whole_dem",
    ),
    pytest.param({**OUTLET_10, "bed": {}}, "bed needs streams", id="bed_without_streams"),
    pytest.param(
        {"bbox": [0, 0, 1, 1], "bed": {}, "streams": STREAMS},
        "needs outlet or polygon",
        id="bed_on_a_bbox_domain",
    ),
    pytest.param(
        {"synthetic": {"size": [10, 10], "cells": [2, 2]}, "crossings": {}, "streams": STREAMS},
        "needs outlet or polygon",
        id="crossings_on_a_synthetic_site",
    ),
    pytest.param(
        {"synthetic": {"size": [10, 10], "cells": [2, 2]}, "streams": STREAMS},
        "builds the site without one",
        id="streams_on_a_synthetic_site",
    ),
    pytest.param(
        {"synthetic": {"size": [100.0, 40.0], "cells": [10, 2]}},
        "needs square cells",
        id="synthetic_cells_not_square",
    ),
    pytest.param(
        {"synthetic": {"shape": "radial_island", "base_elevation": 2}},
        "base_elevation",
        id="island_above_the_sea",
    ),
    pytest.param(
        {"synthetic": {"shape": "flat", "crest_elevation": 5.0}},
        "another shape than 'flat'",
        id="height_of_another_shape",
    ),
    pytest.param({"synthetic": {"cells": [0, 0]}}, "greater than 0", id="synthetic_no_cell"),
    pytest.param({"synthetic": {"size": [-100, 100]}}, "greater than 0", id="synthetic_below_zero"),
    pytest.param({"streams": {}}, "threshold", id="streams_without_threshold"),
    pytest.param({"streams": {"threshold": 500}}, "needs its unit", id="threshold_bare_number"),
    pytest.param(
        {"lakes": {"slope": 1.0}}, "Extra inputs are not permitted", id="removed_lake_key"
    ),
]


@pytest.mark.parametrize(("table", "fragment"), OPTION_ROWS)
def test_a_refused_site_table(table, fragment):
    with pytest.raises(ValidationError) as raised:
        SiteOptions.model_validate(table)
    assert fragment in str(raised.value)


# -- build_site, before any engine runs -------------------------------------------------------


def _dem(**changes) -> Raster:
    values = np.linspace(100.0, 50.0, 8 * 8, dtype=np.float32).reshape(8, 8)
    base = Raster(values, (75.0, 0.0, 1000.0, 0.0, -75.0, 2000.0), "EPSG:2154", -9999.0)
    return Raster(**{**vars(base), **changes})


def _options(domain: dict) -> SiteOptions:
    return SiteOptions.model_validate(domain)


# (DEM changes, domain, error class, code, a fragment of the message)
BUILD_ROWS = [
    pytest.param(
        {},
        {"buffer": "2 km"},
        ConfigError,
        "E102",
        "site.buffer widens",
        id="buffer_without_outlet",
    ),
    pytest.param(
        {},
        {"snap_window": 75.0},
        ConfigError,
        "E102",
        "site.snap_window",
        id="window_without_outlet",
    ),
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
        {},
        DataError,
        "E201",
        "resolution 300 m is outside",
        id="too_coarse",
    ),
    pytest.param(
        {"values": np.full((8, 8), 12000.0, dtype=np.float32)},
        {},
        DataError,
        "E201",
        "elevation range",
        id="elevations",
    ),
    pytest.param(
        {},
        {**OUTLET_10, "outlet": [5000.0, 1700.0]},
        DataError,
        "E201",
        "falls outside the raster",
        id="outlet_outside",
    ),
    pytest.param(
        {"values": np.where(np.arange(64).reshape(8, 8) == 20, np.nan, 100.0).astype(np.float32)},
        {**OUTLET_10, "outlet": [1000.0 + 4.5 * 75.0, 2000.0 - 2.5 * 75.0]},
        DataError,
        "E201",
        "falls on a cell that holds no value",
        id="outlet_on_no_data",
    ),
    pytest.param(
        {},
        {"bbox": [900, 1500, 1300, 1900]},
        TerrainError,
        "E1003",
        "reaches past the DEM",
        id="bbox_past_the_dem",
    ),
    pytest.param(
        {},
        {"resolution": 30},
        TerrainError,
        "E1003",
        "finer than the 75 m pixel",
        id="finer_than_the_dem",
    ),
    pytest.param(
        {},
        {"crs": "EPSG:32630"},
        TerrainError,
        "E1003",
        "differs from the DEM CRS",
        id="site_crs_differs_from_dem",
    ),
    pytest.param(
        {},
        {"polygon": "missing.shp", "buffer": "10 % of area"},
        NotFoundError,
        "E211",
        "is not a file",
        id="polygon_file_missing",
    ),
]


@pytest.mark.parametrize(("changes", "domain", "error", "code", "fragment"), BUILD_ROWS)
def test_a_refused_site(scratch, changes, domain, error, code, fragment):
    options = _options(domain)
    if "polygon" in domain:
        options = _options({**domain, "polygon": str(scratch / "missing.shp")})
    with pytest.raises(error) as raised:
        build_site(options, _dem(**changes), TERRAIN_ENGINES["numpy_d8"], scratch)
    assert raised.value.code == code
    assert fragment in str(raised.value)


def test_a_site_without_a_synthetic_one_needs_a_dem(scratch):
    with pytest.raises(ConfigError) as raised:
        build_site(_options({}), None, TERRAIN_ENGINES["numpy_d8"], scratch)
    assert raised.value.code == "E102"


def test_a_dem_state_is_raw_or_conditioned(scratch):
    with pytest.raises(TerrainError) as raised:
        build_site(_options({}), _dem(), TERRAIN_ENGINES["numpy_d8"], scratch, "burnt")
    assert raised.value.code == "E1003"


@pytest.mark.parametrize("buffer", [0.0, "0.0 m", "0 %", "0 % of area"])
def test_a_buffer_distance_of_zero_is_refused(buffer):
    with pytest.raises(TerrainError) as raised:
        raw_buffer_distance(box(0, 0, 1000, 1000), buffer)
    assert raised.value.code == "E1003"


def test_crop_and_aggregate_refuse_what_the_dem_cannot_give(scratch):
    with pytest.raises(TerrainError, match="reaches past the DEM"):
        crop(_dem(), (0, 0, 10, 10), None, within=False)
    with pytest.raises(TerrainError, match="finer than the 75 m pixel"):
        aggregate(_dem(), 10.0)
