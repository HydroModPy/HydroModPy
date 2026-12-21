"""The column of each cell: bilinear ground, depth models, crossing cells and oracle runs.

Expected numbers come from the v2 (`PreparedSurfaceSampler`, `Surface`, `Domain`) run once on
the small raster below, or from the oracle snapshots of the v2.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.errors import ConfigError, DataError, MeshError
from hydromodpy.grid import Chain, Grid
from hydromodpy.model import surface
from hydromodpy.model.column import (
    COLUMNS,
    RULES,
    ConstantThickness,
    DomainOptions,
    FlatSubstratum,
    RasterSubstratum,
    RasterThickness,
    bottom_under_lowered_top,
    check_grid_matches_dem,
    modflow_column,
    substratum_of,
    top_active_layer,
)
from hydromodpy.terrain.dem import Site

NODATA = -99999.0
DEM = np.array(
    [
        [50.856, 52.368, 58.013, 55.822, 50.941, 54.331],
        [54.791, 51.597, NODATA, 51.137, 53.912, 55.167],
        [54.306, 55.868, 57.378, 59.563, 52.842, 56.485],
        [56.962, 52.927, 50.015, 59.735, 52.984, 53.14],
        [58.917, 55.852, 54.713, 57.733, 50.303, NODATA],
    ]
)
FRAME = surface.Frame(100.0, 250.0, 10.0, 10.0, 5, 6, "EPSG:2154", NODATA)
SITE = Site(
    dem=DEM, xmin=100.0, ymax=250.0, dx=10.0, dy=10.0, crs="EPSG:2154", nodata=NODATA, outline=None
)


def test_bilinear_sample_equals_the_v2():
    x = np.array([100.0, 104.0, 125.0, 131.3, 150.0, 159.0, 160.0, 99.9, 110.0, 155.0])
    y = np.array([250.0, 246.0, 225.0, 231.7, 205.0, 201.0, 200.0, 230.0, 240.0, 245.0])
    expected = [50.856, 50.85600000000001, 57.378, 54.479363382528916, 50.303]
    expected += [np.nan, np.nan, np.nan, 52.403, 54.331]
    np.testing.assert_array_equal(surface.sample_bilinear(DEM, FRAME, x, y), expected)


def test_resample_equals_the_v2():
    expected = [
        [52.35310714285714, 54.78641666666666, 53.53411666666667, 53.76116071428571],
        [54.727000000000004, 55.2017323943662, 55.93317721518988, 54.5722361111111],
        [56.773875, 53.98712698412698, 55.55673015873016, NODATA],
    ]
    np.testing.assert_array_equal(surface.resample_to_shape(DEM, FRAME, 3, 4, NODATA), expected)


SUBSTRATUM = np.array(
    [
        [33.0, 30.727, 35.284, 37.452, 31.658, 35.041],
        [32.385, 35.934, 35.777, 31.75, 36.639, 35.261],
        [35.462, 36.561, 58.5, 36.07, 37.028, 30.819],
        [36.798, 33.151, 33.837, 31.171, 35.587, 32.336],
        [36.969, 32.203, 34.494, 33.197, 34.903, 31.573],
    ]
)
THICKNESS = np.array(
    [
        [5.541, 70.0, 7.257, 6.701, 7.763, 5.617],
        [7.553, 5.507, 7.893, 6.871, 6.821, 7.912],
        [7.361, 7.37, 5.162, 6.108, 5.255, 5.581],
        [5.642, 7.576, 5.38, 5.89, 6.479, 7.548],
        [7.896, 7.124, 5.641, 6.635, 7.118, 5.156],
    ]
)
CONSTANT = [
    [38.356, 39.868, 45.513, 43.322, 38.441, 41.831],
    [42.291, 39.097, NODATA, 38.637, 41.412, 42.667],
    [41.806, 43.368, 44.878, 47.063, 40.342, 43.985],
    [44.462, 40.427, 37.515, 47.235, 40.484, 40.64],
    [46.417, 43.352, 42.213, 45.233, 37.803, NODATA],
]
FLAT = [
    [49.856, 51.368, 55.0, 54.822, 49.941, 53.331],
    [53.791, 50.597, NODATA, 50.137, 52.912, 54.167],
    [53.306, 54.868, 55.0, 55.0, 51.842, 55.0],
    [55.0, 51.927, 49.015, 55.0, 51.984, 52.14],
    [55.0, 54.852, 53.713, 55.0, 49.303, NODATA],
]
RASTER_SUBSTRATUM = [
    [31.0, 28.727, 33.284, 35.452, 29.658, 33.041],
    [30.384999999999998, 33.934, NODATA, 29.75, 34.639, 33.261],
    [33.462, 34.561, 55.878, 34.07, 35.028, 28.819],
    [34.798, 31.151000000000003, 31.837000000000003, 29.171, 33.587, 30.336],
    [34.969, 30.203000000000003, 32.494, 31.197000000000003, 32.903, NODATA],
]
RASTER_THICKNESS = [
    [43.0445, -52.132, 47.6275, 46.270500000000006, 39.7965, 46.4055],
    [43.9615, 43.8365, NODATA, 41.3305, 44.180499999999995, 43.799],
    [43.7645, 45.313, 50.135, 50.901, 45.4595, 48.6135],
    [48.999, 42.063, 42.445, 51.4, 43.7655, 42.318],
    [47.573, 45.666, 46.7515, 48.280499999999996, 40.126, NODATA],
]
DEPTH_MODELS = [
    (ConstantThickness(thickness=12.5), None, CONSTANT),
    (FlatSubstratum(substratum_elevation=55.0), None, FLAT),
    (RasterSubstratum(offset=-2.0, min_thickness=1.5), SUBSTRATUM, RASTER_SUBSTRATUM),
    (RasterThickness(offset=0.5, scale=1.5, min_thickness=1.0), THICKNESS, RASTER_THICKNESS),
]


@pytest.mark.parametrize(("model", "raster", "expected"), DEPTH_MODELS)
def test_depth_models_equal_the_v2(model, raster, expected):
    domain = DomainOptions(depth_model=model)
    with pytest.warns(UserWarning) if model.kind == "raster_substratum" else _quiet():
        bottom = substratum_of(DEM, domain, NODATA, raster)
    np.testing.assert_array_equal(bottom, expected)


class _quiet:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_a_substratum_raster_must_match_the_depth_model():
    with pytest.raises(ConfigError, match="does not read one"):
        substratum_of(DEM, DomainOptions(), NODATA, SUBSTRATUM)
    with pytest.raises(ConfigError, match="reads the raster declared under"):
        substratum_of(DEM, DomainOptions(depth_model=RasterSubstratum()), NODATA, None)
    hole = np.where(np.arange(30).reshape(5, 6) == 7, np.nan, SUBSTRATUM)
    with pytest.raises(DataError, match="leaves 1 of the 28 cells of the domain without a value"):
        substratum_of(DEM, DomainOptions(depth_model=RasterSubstratum()), NODATA, hole)
    with pytest.raises(ConfigError, match="within min_thickness of the top on every cell"):
        substratum_of(DEM, DomainOptions(depth_model=RasterSubstratum()), NODATA, DEM + 5.0)


def test_a_flat_substratum_above_the_ground_is_refused():
    with pytest.raises(ConfigError, match="sits at or above the top on every finite cell"):
        substratum_of(
            DEM, DomainOptions(depth_model=FlatSubstratum(substratum_elevation=70.0)), NODATA
        )


def test_the_raster_depth_rule_asks_for_its_raster():
    rule = RULES["refuse_a_raster_depth_without_its_substratum"][1]

    class Data:
        def __init__(self, substratum):
            self.substratum = substratum

    raster = DomainOptions(depth_model=RasterThickness())
    assert rule(raster, Data(None)).startswith("domain.depth_model kind = 'raster_thickness'")
    assert rule(raster, Data(object())) is None
    assert rule(DomainOptions(), Data(None)) is None


def test_the_bottom_follows_a_top_lowered_far_under_the_centre_sample():
    top = np.array([50.0, 50.0, 50.0, -99999.0])
    centroid = np.array([56.0, 56.0, 50.0, -99999.0])
    bottom = np.array([54.0, 40.0, 40.0, -99999.0])
    out = bottom_under_lowered_top(top, centroid, bottom, 0.1, -9999.0)
    np.testing.assert_array_equal(out, [48.0, 40.0, 40.0, -99999.0])


def _three_cells(offset: float) -> Grid:
    vertices = np.array(
        [
            [100, 200],
            [130, 200],
            [160, 200],
            [100, 250],
            [130, 250],
            [160, 250],
            [180, 200],
            [180, 250],
        ],
        dtype=float,
    )
    cells = np.array([[0, 1, 4, 3], [1, 2, 5, 4], [2, 6, 7, 5]])
    centres = np.array([[115.0, 225.0], [145.0, 225.0], [170.0, 225.0]])
    chain = Chain("rivers", 0, np.array([0, 1]), np.array([offset, 0.0]))
    return Grid(vertices, cells, centres, engine="voronoi", chains=(chain,))


def test_unstructured_column_with_a_crossing_cell_and_an_invalid_cell():
    domain = DomainOptions(depth_model=ConstantThickness(thickness=2.0))
    # Cell 2 has its centre outside the raster, so it is invalid. Cell 0 is crossed by the river.
    # Hand values: its zonal minimum is 50.015 and the bottom follows it at the 2 m column.
    column = modflow_column(_three_cells(3.0), SITE, domain)
    np.testing.assert_allclose(column.top, [50.015, 52.842, -9999.0], rtol=0, atol=1e-12)
    np.testing.assert_allclose(column.botm[0], [48.015, 50.842, -9999.0], rtol=0, atol=1e-12)
    np.testing.assert_array_equal(column.idomain, [[1, 1, 0]])
    np.testing.assert_array_equal(column.ground, column.top)
    # Without a lateral offset the cell keeps its centre sample.
    plain = modflow_column(_three_cells(0.0), SITE, domain)
    np.testing.assert_allclose(plain.top[:2], [55.868, 52.842], rtol=0, atol=1e-12)
    np.testing.assert_allclose(plain.botm[0, :2], [53.868, 50.842], rtol=0, atol=1e-12)


def test_the_centre_column_has_one_layer_and_keeps_nan():
    domain = DomainOptions(depth_model=ConstantThickness(thickness=2.0))
    column = COLUMNS["centre_column"](_three_cells(0.0), SITE, domain)
    assert column.botm.shape == (1, 3)
    np.testing.assert_allclose(column.top[:2], [55.868, 52.842], rtol=0, atol=1e-12)
    assert np.isfinite(column.top[2])  # the mean of its finite corners
    assert column.idomain.tolist() == [[1, 1, 1]]


def test_a_regular_grid_must_sit_on_the_dem_grid():
    vertices = np.array([[100, 200], [160, 200], [160, 250], [100, 250]], dtype=float)
    on_dem = Grid(vertices, np.array([[0, 1, 2, 3]]), np.array([[130.0, 225.0]]), "regular", (1, 1))
    check_grid_matches_dem(on_dem, FRAME)
    shifted = Grid(vertices + 1.0, on_dem.cells, on_dem.centres, "regular", (1, 1))
    with pytest.raises(MeshError, match="differ"):
        check_grid_matches_dem(shifted, FRAME)


def test_top_active_layer():
    idomain = np.array([[0, 1, 0], [-1, 1, 0], [1, 1, 0]])
    np.testing.assert_array_equal(top_active_layer(idomain), [2, 0, -1])


# Oracle runs of the v2: the ground, the bottoms and the idomain it wrote.

ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases"
)
HELPERS = (
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/work/L03/shared"
)
RUNS = [
    ("projects/xt3d_tilted_tensor", "tilted"),
    ("projects/regression_fast_mf6", "example_12_launcher_fast"),
    ("projects/regression_mesh_net", "mesh_net_island_voronoi"),
    ("projects/regression_mesh_net", "mesh_net_island_triangle"),
]


@pytest.mark.parametrize(("case", "run"), RUNS)
def test_oracle_column(case, run, tmp_path):
    if not (ORACLE / case / run / "inputs.npz").exists() or not Path(HELPERS).exists():
        pytest.skip("oracle snapshot or helpers missing")
    sys.path.insert(0, HELPERS)
    from oracle_case import config, inputs, snapshot
    from site_grid import site_and_grid

    site, grid, _, _ = site_and_grid(case, run, tmp_path / "project")
    snap = snapshot(f"{case}/{run}")
    domain = DomainOptions.model_validate(config(snap).get("domain", {}))
    column = modflow_column(grid, site, domain)
    arrays = inputs(snap)
    np.testing.assert_array_equal(column.ground, arrays["hmp/ground/ground"])
    # The text of the .disv file rounds the bottoms at the last digit.
    expected = arrays["mf6/gwf6/disv/botm"].reshape(column.botm.shape)
    np.testing.assert_allclose(column.botm, expected, rtol=0, atol=2e-15)
    np.testing.assert_array_equal(
        column.idomain, arrays["mf6/gwf6/disv/idomain"].reshape(column.idomain.shape)
    )
