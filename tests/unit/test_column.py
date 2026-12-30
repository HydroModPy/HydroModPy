"""Cell columns: depth models, bilinear sampling, river-crossing lowering, and properties."""

from __future__ import annotations

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from hydromodpy.errors import ConfigError, DataError, MeshError
from hydromodpy.grid import Chain, Grid
from hydromodpy.model import ModelOptions, surface
from hydromodpy.model.column import (
    ColumnOptions,
    active_groups,
    bottom_of,
    bottom_under_lowered_top,
    centre_column,
    check_grid_matches_dem,
    layered_column,
    top_active_layer,
    warn_of_cells_cut_off,
)
from hydromodpy.model.properties import RULES
from hydromodpy.terrain.dem import Site
from tests.unit.test_lake_cells import quads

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


def test_bilinear_sample_reproduces_linear_plane_and_nodata():
    """Bilinear sampling is exact on any linear plane z = a*x + b*y + c and NaN outside."""
    xs = 100.0 + (np.arange(6) + 0.5) * 10.0
    ys = 250.0 - (np.arange(5) + 0.5) * 10.0
    xx, yy = np.meshgrid(xs, ys)
    plane = 0.2 * xx - 0.3 * yy + 100.0
    qx = np.array([105.0, 127.3, 155.0, 99.0, 161.0])
    qy = np.array([245.0, 223.8, 205.0, 230.0, 230.0])
    got = surface.sample_bilinear(plane, FRAME, qx, qy)
    np.testing.assert_allclose(got[:3], 0.2 * qx[:3] - 0.3 * qy[:3] + 100.0, atol=1e-12)
    assert np.all(np.isnan(got[3:]))


def _bottom(table: dict, raster: np.ndarray | None = None) -> np.ndarray:
    return bottom_of(DEM, ColumnOptions(**table), NODATA, {} if raster is None else {"m": raster})


def test_depth_models_follow_their_equations():
    valid = DEM != NODATA
    c_bot = _bottom({"thickness": 12.5})
    np.testing.assert_allclose(DEM[valid] - c_bot[valid], 12.5)
    assert np.all(c_bot[~valid] == NODATA)

    f_bot = _bottom({"bottom": 55.0})
    expected_flat = np.minimum(55.0, DEM - 1.0)
    np.testing.assert_allclose(f_bot[valid], expected_flat[valid])
    assert np.all(f_bot[~valid] == NODATA)
    deeper = _bottom({"bottom": {"value": 55.0, "min_thickness": 4.0}})
    np.testing.assert_allclose(deeper[valid], np.minimum(55.0, DEM - 4.0)[valid])

    assumed = _bottom({})
    np.testing.assert_allclose(DEM[valid] - assumed[valid], 50.0)
    np.testing.assert_allclose(DEM[valid] - _bottom({"assumed_thickness": 8.0})[valid], 8.0)

    sub = DEM - 10.0
    sub[2, 2] = DEM[2, 2] + 1.0  # capped to top - min_thickness
    with pytest.warns(UserWarning):
        r_bot = _bottom({"bottom": {"map": "m", "offset": -2.0, "min_thickness": 1.5}}, sub)
    np.testing.assert_allclose(r_bot[valid], np.minimum(sub[valid] - 2.0, DEM[valid] - 1.5))

    thickness = {"map": "m", "offset": 0.5, "scale": 1.5, "min_thickness": 1.0}
    t_bot = _bottom({"thickness": thickness}, np.full_like(DEM, 8.0))
    np.testing.assert_allclose(t_bot[valid], DEM[valid] - 1.5 * 8.0 + 0.5)


def test_substratum_raster_refusals():
    raster = {"bottom": {"map": "m"}}
    hole = np.where(np.arange(30).reshape(5, 6) == 7, np.nan, DEM - 10.0)
    with pytest.raises(DataError) as exc:
        _bottom(raster, hole)
    assert exc.value.code == "E201"
    with pytest.raises(ConfigError) as exc:
        _bottom(raster, DEM + 5.0)
    assert exc.value.code == "E101"
    with pytest.raises(ConfigError) as exc:
        _bottom({"bottom": 70.0})
    assert exc.value.code == "E101"


@pytest.mark.parametrize(
    "table",
    [
        {"thickness": {"map": "s"}},
        {"layers": {"surfaces": [{"name": "a", "map": "s"}, {"name": "b"}]}},
    ],
)
def test_a_map_the_column_reads_must_be_in_the_data(table):
    rule = RULES["refuse_a_map_the_data_do_not_hold"][1]

    class Data:
        def __init__(self, *names):
            self.maps = dict.fromkeys(names)

    model = ModelOptions(**table)
    assert rule(model, Data()) is not None
    assert rule(model, Data("s")) is None
    assert rule(ModelOptions(), Data()) is None


def test_bottom_tracks_lowered_top_when_column_thins():
    top = np.array([50.0, 50.0, 50.0, NODATA])
    centroid = np.array([56.0, 56.0, 50.0, NODATA])
    bottom = np.array([54.0, 40.0, 40.0, NODATA])
    out = bottom_under_lowered_top(top, centroid, bottom, 0.1, -9999.0, 0.1)
    # Cell 0: centre column = 2 m, lowered top < bottom -> bottom shifts to 50 - 2 = 48 m.
    # Cell 1: remaining column 10 m >= 10% of 16 m -> unchanged.
    np.testing.assert_array_equal(out, [48.0, 40.0, 40.0, NODATA])
    # A share of 70 % is not left in cell 1 either: 16 m under 50 m puts its bottom at 34 m.
    out = bottom_under_lowered_top(top, centroid, bottom, 0.1, -9999.0, 0.7)
    np.testing.assert_array_equal(out, [48.0, 34.0, 40.0, NODATA])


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


def test_unstructured_column_lowers_crossing_cells():
    domain = ColumnOptions(thickness=2.0)
    column = layered_column(_three_cells(3.0), SITE, domain)
    # Cell 0 is crossed by the river: takes min DEM pixel (50.015) and keeps 2 m column.
    np.testing.assert_allclose(column.top, [50.015, 52.842, -9999.0], atol=1e-12)
    np.testing.assert_allclose(column.botm[0], [48.015, 50.842, -9999.0], atol=1e-12)
    np.testing.assert_array_equal(column.idomain, [[1, 1, 0]])
    plain = layered_column(_three_cells(0.0), SITE, domain)
    assert plain.top[0] > column.top[0]


def test_centre_column_is_one_layer_with_corner_fallback():
    domain = ColumnOptions(thickness=2.0)
    column = centre_column(_three_cells(0.0), SITE, domain)
    assert column.botm.shape == (1, 3)
    assert np.isfinite(column.top[2])  # mean of finite corners
    assert column.idomain.tolist() == [[1, 1, 1]]


def test_regular_grid_must_match_dem_bounds():
    vertices = np.array([[100, 200], [160, 200], [160, 250], [100, 250]], dtype=float)
    on_dem = Grid(vertices, np.array([[0, 1, 2, 3]]), np.array([[130.0, 225.0]]), "regular", (1, 1))
    check_grid_matches_dem(on_dem, FRAME)
    shifted = Grid(vertices + 1.0, on_dem.cells, on_dem.centres, "regular", (1, 1))
    with pytest.raises(MeshError) as exc:
        check_grid_matches_dem(shifted, FRAME)
    assert exc.value.code == "E303"


def test_top_active_layer():
    idomain = np.array([[0, 1, 0], [-1, 1, 0], [1, 1, 0]])
    np.testing.assert_array_equal(top_active_layer(idomain), [2, 0, -1])


@given(
    thickness=st.floats(min_value=1.0, max_value=200.0),
    nlay=st.integers(min_value=1, max_value=6),
    decay=st.floats(min_value=1.1, max_value=2.5),
)
@settings(max_examples=40)
def test_property_layered_column_thicknesses_sum_to_ground_minus_bottom(thickness, nlay, decay):
    """On every active cell, layer thicknesses are positive and sum to ground - botm[-1]."""
    grid = _three_cells(0.0)
    domain = ColumnOptions(thickness=thickness, layers={"n": nlay, "growth": decay})
    col = layered_column(grid, SITE, domain)
    active_cols = (col.idomain > 0).all(axis=0)
    assert active_cols.any()
    thick = col.thickness[:, active_cols]
    assert np.all(thick > 0.0)
    np.testing.assert_allclose(
        thick.sum(axis=0), col.ground[active_cols] - col.botm[-1, active_cols], rtol=1e-11
    )
    np.testing.assert_allclose(thick.sum(axis=0), thickness, rtol=1e-11)


# a row of five cells on two layers, 1 where active, and the size of each group
GROUPS = [
    pytest.param([[1, 1, 1, 1, 1], [1, 1, 1, 1, 1]], [], [10], id="whole"),
    pytest.param([[1, 1, 0, 1, 1], [1, 1, 0, 1, 1]], [], [4, 4], id="cut"),
    pytest.param([[1, 1, 0, 1, 1], [1, 1, 1, 1, 1]], [], [9], id="joined_below"),
    pytest.param([[1, 1, 0, 1, 1], [0, 0, 0, 0, 0]], [[2]], [4], id="joined_by_a_lake"),
    pytest.param([[1, -1, 1, 0, 0], [0, 1, 0, 0, 0]], [], [1, 1, 1], id="pass_through"),
    pytest.param([[0, 0, 0, 0, 0], [0, 0, 0, 0, 0]], [], [], id="none"),
]


@pytest.mark.parametrize(("idomain", "lakes", "sizes"), GROUPS)
def test_the_groups_of_cells_the_water_can_cross(idomain, lakes, sizes, recwarn):
    grid = quads(1, 5)
    assert active_groups(grid, np.array(idomain), lakes).tolist() == sizes
    warn_of_cells_cut_off(grid, np.array(idomain), lakes)
    assert len(recwarn) == (len(sizes) > 1)
