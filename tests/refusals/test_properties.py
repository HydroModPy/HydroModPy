"""Property, support, and vertical-profile refusals: one row per refusal with error class and code."""

from __future__ import annotations

import numpy as np
import pytest
from pydantic import ValidationError

from hydromodpy.errors import ConfigError, MeshError, SolverError
from hydromodpy.grid import Grid
from hydromodpy.model.column import Column
from hydromodpy.model.profile import VerticalProfile
from hydromodpy.model.properties import (
    RULES,
    ParamOptions,
    check_params,
    k33_of,
    map_properties,
    require_positive_storage,
    si_value,
)
from hydromodpy.model.raster import raster_cells
from hydromodpy.model.supports import BandsOptions, RingsOptions, build_support, zone_fractions
from hydromodpy.terrain.dem import Raster

X0, Y0 = 351_234.5, 6_789_012.25
BOUNDS = (X0, Y0, X0 + 20.0, Y0 + 20.0)


def _param(field: dict) -> ParamOptions:
    return ParamOptions.model_validate({"field": field})


def _k_param(**field) -> ParamOptions:
    return ParamOptions.model_validate({"field": {"id": "K", "kind": "homogeneous", **field}})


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
    pytest.param(lambda: _param({"kind": "homogeneous"}), id="homogeneous_without_value"),
    pytest.param(lambda: _param({"kind": "heterogeneous"}), id="heterogeneous_without_values"),
    pytest.param(
        lambda: _param({"kind": "heterogeneous", "values_source": "csv"}), id="csv_no_file"
    ),
    pytest.param(
        lambda: _param({"kind": "heterogeneous", "values": {"a": 1e-5}}),
        id="heterogeneous_no_support",
    ),
    pytest.param(
        lambda: _param({"kind": "heterogeneous", "values": {}, "field_spatial_id": "s"}),
        id="empty_values",
    ),
    pytest.param(
        lambda: _param(
            {"kind": "heterogeneous", "values": {"catchment": 1e-5}, "field_spatial_id": "s"}
        ),
        id="reserved_catchment_zone",
    ),
    pytest.param(lambda: VerticalProfile(kind="exponential"), id="exponential_no_depth"),
    pytest.param(
        lambda: VerticalProfile(kind="exponential", characteristic_depth=-1.0),
        id="negative_char_depth",
    ),
    pytest.param(
        lambda: VerticalProfile(kind="exponential", characteristic_depth=10.0, min_factor=2.0),
        id="min_factor_gt_1",
    ),
    pytest.param(
        lambda: VerticalProfile(kind="exponential", characteristic_depth=10.0, ground_low=1.0),
        id="graded_incomplete",
    ),
    pytest.param(
        lambda: VerticalProfile(kind="tabulated", depths=[0.0], factors=[1.0], ground_low=1.0),
        id="graded_on_tabulated",
    ),
    pytest.param(
        lambda: VerticalProfile(
            kind="exponential",
            characteristic_depth=10.0,
            characteristic_depth_high=50.0,
            ground_low=200.0,
            ground_high=100.0,
        ),
        id="ground_high_below_low",
    ),
    pytest.param(
        lambda: VerticalProfile(kind="tabulated", factors=[1.0]), id="tabulated_no_depths"
    ),
    pytest.param(
        lambda: VerticalProfile(kind="tabulated", depths=[0.0, 0.0], factors=[1.0, 1.0]),
        id="tabulated_non_increasing",
    ),
    pytest.param(
        lambda: VerticalProfile(kind="tabulated", depths=[1.0], factors=[1.0]),
        id="tabulated_nonzero_first_depth",
    ),
    pytest.param(
        lambda: VerticalProfile(kind="tabulated", depths=[0.0], factors=[0.5]),
        id="tabulated_nonunit_first_factor",
    ),
    pytest.param(
        lambda: BandsOptions(kind="generated_bands", breaks=[0.5, 0.2], labels=["a", "b", "c"]),
        id="breaks_unordered",
    ),
    pytest.param(
        lambda: BandsOptions(kind="generated_bands", breaks=[0.5, 0.5], labels=["a", "b", "c"]),
        id="breaks_duplicated",
    ),
    pytest.param(
        lambda: BandsOptions(kind="generated_bands", breaks=[0.5], labels=["a"]),
        id="labels_wrong_length",
    ),
    pytest.param(
        lambda: BandsOptions(kind="generated_bands", breaks=[1.5], labels=["a", "b"]),
        id="relative_break_oob",
    ),
    pytest.param(
        lambda: BandsOptions(
            kind="generated_bands", coordinate_mode="absolute", breaks=[-5.0], labels=["a", "b"]
        ),
        id="absolute_break_negative",
    ),
    pytest.param(
        lambda: RingsOptions(kind="generated_rings", radii=[0.5, 0.2], labels=["a", "b", "c"]),
        id="radii_unordered",
    ),
]


@pytest.mark.parametrize("build", OPTIONS)
def test_options_refusal(build):
    with pytest.raises(ValidationError):
        build()


DIRECT = [
    pytest.param(lambda: si_value("K", 1e3, "m/s"), ValueError, None, id="k_above_bounds"),
    pytest.param(lambda: si_value("Sy", 2.0, ""), ValueError, None, id="sy_above_one"),
    pytest.param(lambda: si_value("angle2", 100.0, ""), ValueError, None, id="angle2_oob"),
    pytest.param(lambda: si_value("Ss", 1e-5, "m/s"), ValueError, None, id="ss_wrong_unit"),
    pytest.param(lambda: check_params(["K", "K"], {}), ValueError, None, id="duplicate_param_list"),
    pytest.param(
        lambda: check_params(["K"], {"K33": _k_param(value=1e-6), "K": _k_param(value=1e-5)}),
        ValueError,
        None,
        id="retired_id",
    ),
    pytest.param(
        lambda: check_params(["K"], {"Kz": _k_param(value=1e-6), "K": _k_param(value=1e-5)}),
        ValueError,
        None,
        id="never_read_id",
    ),
    pytest.param(
        lambda: check_params(["K", "Sy"], {"K": _k_param(value=1e-5)}),
        ValueError,
        None,
        id="param_list_missing_payload",
    ),
    pytest.param(
        lambda: check_params(["K"], {"K": _k_param(value=1e-5), "Sy": _k_param(value=0.1)}),
        ValueError,
        None,
        id="payload_missing_from_list",
    ),
    pytest.param(
        lambda: check_params(
            ["K"], {"K": _param({"id": "Kv", "kind": "homogeneous", "value": 1e-5})}
        ),
        ValueError,
        None,
        id="field_id_mismatch",
    ),
    pytest.param(
        lambda: build_support(
            "s",
            BandsOptions(
                kind="generated_bands",
                coordinate_mode="absolute",
                breaks=[X0 - 5.0],
                labels=["a", "b"],
            ),
            BOUNDS,
        ),
        ConfigError,
        "E101",
        id="breaks_outside_extent",
    ),
    pytest.param(
        lambda: build_support(
            "s",
            RingsOptions(
                kind="generated_rings",
                coordinate_mode="absolute",
                radii=[30.0],
                labels=["a", "b"],
                center_x=X0 + 10.0,
                center_y=Y0 + 10.0,
            ),
            BOUNDS,
        ),
        ConfigError,
        "E101",
        id="radius_outside_inscribed",
    ),
    pytest.param(
        lambda: build_support(
            "s",
            RingsOptions(
                kind="generated_rings",
                coordinate_mode="absolute",
                radii=[1.0],
                labels=["a", "b"],
                center_x=X0 - 5.0,
            ),
            BOUNDS,
        ),
        ConfigError,
        "E101",
        id="center_outside",
    ),
    pytest.param(
        lambda: k33_of(np.ones((1, 1)), np.ones((1, 1)), 2.0), ConfigError, "E101", id="kv_and_vka"
    ),
    pytest.param(lambda: k33_of(np.ones((1, 1)), None, 0.0), ConfigError, "E101", id="vka_zero"),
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
            build_support(
                "s",
                BandsOptions(
                    kind="generated_bands",
                    coordinate_mode="absolute",
                    breaks=[X0 + 12.0],
                    labels=["west", "east"],
                ),
                BOUNDS,
            ),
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
            params={"Ss": _param({"kind": "homogeneous", "value": -1e-5})},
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
    params_map = {"K": _param({"kind": "raster", "map": "m"})}
    with pytest.raises(SolverError) as exc:
        map_properties(params_map, ["K"], _quad_grid(), _column(1, 4), maps={"m": raster})
    assert exc.value.code == "E405"

    # Missing raster map -> ConfigError E101.
    with pytest.raises(ConfigError) as exc:
        map_properties(params_map, ["K"], _quad_grid(), _column(1, 4), maps={})
    assert exc.value.code == "E101"

    # Missing zone key -> ConfigError E101.
    bands = BandsOptions(
        kind="generated_bands",
        coordinate_mode="absolute",
        breaks=[X0 + 12.0],
        labels=["west", "east"],
    )
    supports = {"k_bands": build_support("k_bands", bands, BOUNDS)}
    params_z = {
        "K": _param(
            {"kind": "heterogeneous", "values": {"west": 1e-5}, "field_spatial_id": "k_bands"}
        )
    }
    with pytest.raises(ConfigError) as exc:
        map_properties(params_z, ["K"], _quad_grid(), _column(1, 4), supports=supports)
    assert exc.value.code == "E101"


def test_cross_section_rules():
    flow = type("Flow", (), {})()
    flow.param = {
        "angle1": ParamOptions.model_validate(
            {
                "field": {"kind": "homogeneous", "value": 30.0},
                "field_vertical_profile": {"kind": "exponential", "characteristic_depth": 10.0},
            }
        )
    }
    assert RULES["refuse_an_angle_with_a_depth_profile"][1](flow) is not None

    flow.param = {"K": _param({"kind": "raster", "map": "m"})}
    data = type("Data", (), {"property_map": None})()
    assert RULES["refuse_property_maps_that_do_not_match"][1](flow, data) is not None


def test_require_positive_storage_laws():
    """Storage is checked only on a transient period, per cell kind; Ss = 0 on a convertible cell is the Dupuit approximation."""
    active = np.array([[True, True]])
    convertible = np.array([[True, False]])
    sy, ss = np.array([[0.1, 0.2]]), np.array([[0.0, 1e-5]])
    require_positive_storage(
        sy, ss, active=active, convertible=convertible, steady=np.array([False]), params={}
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
