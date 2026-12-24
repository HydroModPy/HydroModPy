"""Property, support, and vertical-profile refusals: one row per refusal with error class and code."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest
from pydantic import ValidationError

from hydromodpy.data.rasters import MapEntry
from hydromodpy.errors import ConfigError, MeshError, SolverError
from hydromodpy.grid import Grid
from hydromodpy.model.column import Column
from hydromodpy.model.options import ModelOptions
from hydromodpy.model.profile import VerticalProfile
from hydromodpy.model.properties import (
    RULES,
    PropertyOptions,
    PropertyValue,
    map_properties,
    require_positive_storage,
    si_value,
)
from hydromodpy.model.raster import raster_cells
from hydromodpy.model.supports import ZoneOptions, build_support, zone_fractions
from hydromodpy.terrain.dem import Raster

X0, Y0 = 351_234.5, 6_789_012.25
BOUNDS = (X0, Y0, X0 + 20.0, Y0 + 20.0)


def _grid_with_zone(zone: int) -> Grid:
    verts = np.array([[0, 0], [10, 0], [10, 10], [0, 10]], dtype=float) + [X0, Y0]
    cells = np.array([[0, 1, 2, 3]])
    return Grid(
        vertices=verts,
        cells=cells,
        centres=verts[cells].mean(axis=1),
        engine="voronoi",
        cell_zone=np.array([zone], dtype=np.int32),
        zone_names=("west", "east"),
    )


def _quad_grid() -> Grid:
    verts = np.array(
        [[0, 0], [10, 0], [20, 0], [0, 10], [10, 10], [20, 10], [0, 20], [10, 20], [20, 20]],
        dtype=float,
    ) + [X0, Y0]
    cells = np.array([[0, 1, 4, 3], [1, 2, 5, 4], [3, 4, 7, 6], [4, 5, 8, 7]])
    return Grid(
        vertices=verts,
        cells=cells,
        centres=verts[cells].mean(axis=1),
        engine="regular",
        crs="EPSG:2154",
    )


def _column(nlay: int, n: int) -> Column:
    return Column(
        ground=np.full(n, 10.0),
        top=np.full(n, 10.0),
        botm=np.full((nlay, n), 10.0 - 5.0 * (np.arange(nlay) + 1)[:, None]),
        idomain=np.ones((nlay, n), dtype=int),
    )


OPTIONS = [
    pytest.param(lambda: PropertyValue(), id="homogeneous_without_value"),
    pytest.param(lambda: PropertyValue(zones="s"), id="heterogeneous_without_values"),
    pytest.param(lambda: PropertyValue(values={"a": 1e-5}), id="heterogeneous_no_support"),
    pytest.param(lambda: PropertyValue(zones="s", values={}), id="empty_values"),
    pytest.param(
        lambda: PropertyValue(zones="s", values={"catchment": 1e-5}), id="reserved_catchment_zone"
    ),
    pytest.param(lambda: PropertyOptions(K=1e-5, K33=1e-6), id="retired_id"),
    pytest.param(lambda: PropertyOptions(K=1e-5, Kz=1e-6), id="never_read_id"),
    pytest.param(lambda: PropertyOptions(K=1e-5, Kv=1e-6, K_over_Kv=2.0), id="kv_and_vka"),
    pytest.param(lambda: PropertyOptions(K=1e-5, K_over_Kv=0.0), id="vka_zero"),
    pytest.param(
        lambda: PropertyOptions(K=1e-5, angle1={"value": 30.0, "profile": 10.0}),
        id="angle_with_depth_profile",
    ),
    pytest.param(lambda: VerticalProfile(), id="exponential_no_depth"),
    pytest.param(lambda: VerticalProfile(depth=-1.0), id="negative_char_depth"),
    pytest.param(lambda: VerticalProfile(depth=10.0, min_factor=2.0), id="min_factor_gt_1"),
    pytest.param(lambda: VerticalProfile(depth=10.0, ground_low=1.0), id="graded_incomplete"),
    pytest.param(
        lambda: VerticalProfile(
            depths=[0.0], factors=[1.0], depth_high=50.0, ground_low=1.0, ground_high=2.0
        ),
        id="graded_on_tabulated",
    ),
    pytest.param(
        lambda: VerticalProfile(depth=10.0, depth_high=50.0, ground_low=200.0, ground_high=100.0),
        id="ground_high_below_low",
    ),
    pytest.param(lambda: VerticalProfile(factors=[1.0]), id="tabulated_no_depths"),
    pytest.param(
        lambda: VerticalProfile(depths=[0.0, 0.0], factors=[1.0, 1.0]),
        id="tabulated_non_increasing",
    ),
    pytest.param(
        lambda: VerticalProfile(depths=[1.0], factors=[1.0]), id="tabulated_nonzero_first_depth"
    ),
    pytest.param(
        lambda: VerticalProfile(depths=[0.0], factors=[0.5]), id="tabulated_nonunit_first_factor"
    ),
    pytest.param(
        lambda: ZoneOptions(x=["50 %", "20 %"], names=["a", "b", "c"]), id="breaks_unordered"
    ),
    pytest.param(
        lambda: ZoneOptions(x=["50 %", "50 %"], names=["a", "b", "c"]), id="breaks_duplicated"
    ),
    pytest.param(lambda: ZoneOptions(x=["50 %"], names=["a"]), id="labels_wrong_length"),
    pytest.param(lambda: ZoneOptions(x=["150 %"], names=["a", "b"]), id="relative_break_oob"),
    pytest.param(
        lambda: ZoneOptions(radii=["50 %", "20 %"], names=["a", "b", "c"]), id="radii_unordered"
    ),
]


@pytest.mark.parametrize("build", OPTIONS)
def test_options_refusal(build):
    with pytest.raises(ValidationError):
        build()


def _support(names=("west", "east"), **cuts):
    return build_support("s", ZoneOptions(names=list(names), **cuts), BOUNDS)


DIRECT = [
    pytest.param(lambda: si_value("K", 1e3, "m/s"), ValueError, None, id="k_above_bounds"),
    pytest.param(lambda: si_value("Sy", 2.0, ""), ValueError, None, id="sy_above_one"),
    pytest.param(lambda: si_value("angle2", 100.0, ""), ValueError, None, id="angle2_oob"),
    pytest.param(lambda: si_value("Ss", 1e-5, "m/s"), ValueError, None, id="ss_wrong_unit"),
    pytest.param(lambda: _support(x=[-5.0]), ConfigError, "E101", id="absolute_break_negative"),
    pytest.param(lambda: _support(x=[X0 - 5.0]), ConfigError, "E101", id="breaks_outside_extent"),
    pytest.param(
        lambda: _support(radii=[30.0], centre=(X0 + 10.0, Y0 + 10.0)),
        ConfigError,
        "E101",
        id="radius_outside_inscribed",
    ),
    pytest.param(
        lambda: _support(radii=[1.0], centre=(X0 - 5.0, Y0 + 10.0)),
        ConfigError,
        "E101",
        id="center_outside",
    ),
    pytest.param(
        lambda: raster_cells(
            _quad_grid(),
            Raster(
                values=np.array([[1.0, 0.0], [1.0, 1.0]]),
                transform=(10.0, 0.0, X0, 0.0, -10.0, Y0 + 20.0),
                crs="EPSG:2154",
                nodata=None,
            ),
            mean="geometric",
            name="m",
        ),
        ConfigError,
        "E101",
        id="geometric_mean_non_positive",
    ),
    pytest.param(
        lambda: zone_fractions(
            _grid_with_zone(1),
            _support(x=[X0 + 12.0]),
        ),
        MeshError,
        "E302",
        id="engine_zone_disagrees",
    ),
    pytest.param(
        lambda: require_positive_storage(
            np.array([[0.0]]),
            np.array([[1e-5]]),
            active=np.array([[True]]),
            convertible=np.array([[True]]),
            steady=np.array([False]),
        ),
        SolverError,
        "E405",
        id="sy_zero_on_convertible_transient",
    ),
    pytest.param(
        lambda: require_positive_storage(
            np.array([[-0.1]]),
            None,
            active=np.array([[True]]),
            convertible=np.array([[True]]),
            steady=np.array([True, False]),
        ),
        SolverError,
        "E405",
        id="sy_negative_on_convertible_transient",
    ),
    pytest.param(
        lambda: require_positive_storage(
            np.array([[np.nan]]),
            None,
            active=np.array([[True]]),
            convertible=np.array([[True]]),
            steady=np.array([False]),
        ),
        SolverError,
        "E405",
        id="sy_nan_on_convertible_transient",
    ),
    pytest.param(
        lambda: require_positive_storage(
            None,
            np.array([[0.0]]),
            active=np.array([[True]]),
            convertible=np.array([[False]]),
            steady=np.array([False]),
        ),
        SolverError,
        "E405",
        id="ss_zero_on_confined_transient",
    ),
    pytest.param(
        lambda: require_positive_storage(
            np.array([[0.1]]),
            np.array([[-1e-5]]),
            active=np.array([[True]]),
            convertible=np.array([[False]]),
            steady=np.array([False]),
            properties={"Ss": PropertyValue(value=-1e-5)},
        ),
        SolverError,
        "E405",
        id="ss_negative_on_confined_transient",
    ),
]


@pytest.mark.parametrize(("build", "error", "code"), DIRECT)
def test_direct_refusal(build, error, code):
    with pytest.raises(error) as raised:
        build()
    if code is not None:
        assert raised.value.code == code


def test_map_properties_refusals():
    # Nodata raster leaves uncovered active cells at 0 -> SolverError E405.
    raster = Raster(
        values=np.array([[1e-5, 1e-5], [-9999.0, -9999.0]]),
        transform=(10.0, 0.0, X0, 0.0, -10.0, Y0 + 20.0),
        crs="EPSG:2154",
        nodata=-9999.0,
    )
    properties = {"K": PropertyValue(map="m")}
    with pytest.raises(SolverError) as exc:
        map_properties(properties, _quad_grid(), _column(1, 4), maps={"m": raster})
    assert exc.value.code == "E405"

    # Missing raster map -> ConfigError E101.
    with pytest.raises(ConfigError) as exc:
        map_properties(properties, _quad_grid(), _column(1, 4), maps={})
    assert exc.value.code == "E101"

    # Missing zone key -> ConfigError E101.
    supports = {"s": _support(x=[X0 + 12.0])}
    zonal = {"K": PropertyValue(zones="s", values={"west": 1e-5})}
    with pytest.raises(ConfigError) as exc:
        map_properties(zonal, _quad_grid(), _column(1, 4), supports=supports)
    assert exc.value.code == "E101"


def test_cross_section_rules():
    model = ModelOptions(K={"map": "m"})
    data = SimpleNamespace(maps={})
    assert RULES["refuse_a_map_the_data_do_not_hold"][1](model, data) is not None


@pytest.mark.parametrize(
    ("map_unit", "property_unit", "refused"),
    [
        ("m/day", "m/day", True),
        ("m/s", "m/s", True),
        ("m/day", None, False),
        (None, "m/day", False),
    ],
)
def test_the_unit_of_a_map_is_written_once(map_unit, property_unit, refused):
    model = ModelOptions(K={"map": "m", "unit": property_unit})
    data = SimpleNamespace(maps={"m": MapEntry(path="k.tif", unit=map_unit)})
    said = RULES["refuse_a_map_unit_written_twice"][1](model, data)
    if refused:
        assert "[data.maps.m] and [model.K] both give the unit" in said
    else:
        assert said is None


def test_require_positive_storage_laws():
    """Storage is checked only on a transient period, per cell kind; Ss = 0 on a convertible cell is the Dupuit approximation."""
    active = np.array([[True, True]])
    convertible = np.array([[True, False]])
    sy, ss = np.array([[0.1, 0.2]]), np.array([[0.0, 1e-5]])
    require_positive_storage(
        sy, ss, active=active, convertible=convertible, steady=np.array([False]), properties={}
    )
    # Every period steady: nothing is checked, even Sy = 0.
    require_positive_storage(
        np.zeros((1, 2)),
        None,
        active=active,
        convertible=active,
        steady=np.array([True, True]),
    )
    # Inactive cells are never checked.
    require_positive_storage(
        np.array([[0.0, 0.0]]),
        None,
        active=np.array([[False, False]]),
        convertible=active,
        steady=np.array([False]),
    )


def test_a_table_that_is_not_in_the_project_folder_is_refused(tmp_path):
    zonal = {"K": PropertyValue(zones="s", path="zones.csv")}
    supports = {"s": _support(x=[X0 + 12.0])}
    with pytest.raises(ConfigError, match=r"no file .*zones\.csv") as exc:
        map_properties(zonal, _quad_grid(), _column(1, 4), supports=supports, folder=tmp_path)
    assert exc.value.code == "E101"


def test_a_vertical_conductivity_that_misses_an_active_cell_is_refused():
    supports = {"s": _support(x=[X0 + 12.0])}
    raster = Raster(
        values=np.array([[1e-5, 1e-5], [-9999.0, -9999.0]]),
        transform=(10.0, 0.0, X0, 0.0, -10.0, Y0 + 20.0),
        crs="EPSG:2154",
        nodata=-9999.0,
    )
    properties = {"K": PropertyValue(value=1e-4), "Kv": PropertyValue(map="m")}
    with pytest.raises(SolverError, match="Kv is non-positive") as exc:
        map_properties(
            properties, _quad_grid(), _column(1, 4), supports=supports, maps={"m": raster}
        )
    assert exc.value.code == "E405"


@pytest.mark.parametrize(
    "cuts", [[800.0, "10 %"], ["90 %", 100.0], [500.0, "50 %"]], ids=["m%", "%m", "equal"]
)
def test_cuts_that_mix_metres_and_shares_increase_on_the_domain(cuts):
    options = ZoneOptions(x=cuts, names=["a", "b", "c"])
    with pytest.raises(ConfigError, match="must increase") as exc:
        build_support("s", options, (0.0, 0.0, 1000.0, 1000.0))
    assert exc.value.code == "E101"
