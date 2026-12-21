"""Property refusals: one input per row, its error class, its code and the start of its sentence.

The options rows are the Pydantic validators of `[flow.param.*]`, `[domain.supports.*]` and
`[flow.param.*.field_vertical_profile]` (the loader turns them into ConfigError E101, so the
row gives the ValueError text and no code). The direct rows call the build functions, which
raise ConfigError, SolverError, MeshError or ValueError themselves.
"""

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
    overrides,
    si_value,
)
from hydromodpy.model.raster import raster_cells
from hydromodpy.model.supports import (
    BandsOptions,
    RingsOptions,
    build_support,
    zone_fractions,
)
from hydromodpy.terrain.dem import Raster

X0, Y0 = 351_234.5, 6_789_012.25
BOUNDS = (X0, Y0, X0 + 20.0, Y0 + 20.0)


def _param(field: dict) -> ParamOptions:
    return ParamOptions.model_validate({"field": field})


def _k_param(**field) -> ParamOptions:
    return ParamOptions.model_validate({"field": {"id": "K", "kind": "homogeneous", **field}})


OPTIONS = [
    pytest.param(
        lambda: _param({"kind": "homogeneous"}),
        ValidationError,
        None,
        "Homogeneous field requires 'value'",
        id="homogeneous_without_value",
    ),
    pytest.param(
        lambda: _param({"kind": "heterogeneous"}),
        ValidationError,
        None,
        "field.values is required when values_source='inline'",
        id="heterogeneous_without_values",
    ),
    pytest.param(
        lambda: _param({"kind": "heterogeneous", "values_source": "csv"}),
        ValidationError,
        None,
        "field.values_csv_file is required when values_source='csv'",
        id="csv_without_file",
    ),
    pytest.param(
        lambda: _param({"kind": "heterogeneous", "values": {"a": 1e-5}}),
        ValidationError,
        None,
        "field.field_spatial_id is required for heterogeneous mapping",
        id="heterogeneous_without_support",
    ),
    pytest.param(
        lambda: _param({"kind": "heterogeneous", "values": {}, "field_spatial_id": "s"}),
        ValidationError,
        None,
        "field.values cannot be empty",
        id="empty_values",
    ),
    pytest.param(
        lambda: _param(
            {"kind": "heterogeneous", "values": {"catchment": 1e-5}, "field_spatial_id": "s"}
        ),
        ValidationError,
        None,
        "field.values: 'catchment' cannot name a zone:",
        id="catchment_zone_key",
    ),
    pytest.param(
        lambda: VerticalProfile(kind="exponential"),
        ValidationError,
        None,
        "vertical_profile kind='exponential' requires 'characteristic_depth'",
        id="exponential_without_depth",
    ),
    pytest.param(
        lambda: VerticalProfile(kind="exponential", characteristic_depth=-1.0),
        ValidationError,
        None,
        "vertical_profile.characteristic_depth must be > 0",
        id="negative_characteristic_depth",
    ),
    pytest.param(
        lambda: VerticalProfile(kind="exponential", characteristic_depth=10.0, min_factor=2.0),
        ValidationError,
        None,
        "vertical_profile.min_factor must be in [0, 1]",
        id="min_factor_above_one",
    ),
    pytest.param(
        lambda: VerticalProfile(kind="exponential", characteristic_depth=10.0, ground_low=1.0),
        ValidationError,
        None,
        "vertical_profile needs characteristic_depth_high, ground_low, ground_high together",
        id="graded_partial",
    ),
    pytest.param(
        lambda: VerticalProfile(kind="tabulated", depths=[0.0], factors=[1.0], ground_low=1.0),
        ValidationError,
        None,
        "grade an exponential profile only",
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
        ValidationError,
        None,
        "vertical_profile.ground_high must be above ground_low",
        id="ground_high_below_low",
    ),
    pytest.param(
        lambda: VerticalProfile(kind="tabulated", factors=[1.0]),
        ValidationError,
        None,
        "vertical_profile kind='tabulated' requires 'depths'",
        id="tabulated_without_depths",
    ),
    pytest.param(
        lambda: VerticalProfile(kind="tabulated", depths=[0.0, 0.0], factors=[1.0, 1.0]),
        ValidationError,
        None,
        "vertical_profile depths must be strictly increasing",
        id="tabulated_not_increasing",
    ),
    pytest.param(
        lambda: VerticalProfile(kind="tabulated", depths=[1.0], factors=[1.0]),
        ValidationError,
        None,
        "vertical_profile tabulated first depth must be 0.0",
        id="tabulated_first_depth",
    ),
    pytest.param(
        lambda: VerticalProfile(kind="tabulated", depths=[0.0], factors=[0.5]),
        ValidationError,
        None,
        "vertical_profile tabulated factor at depth 0.0 must be 1.0",
        id="tabulated_first_factor",
    ),
    pytest.param(
        lambda: BandsOptions(kind="generated_bands", breaks=[0.5, 0.2], labels=["a", "b", "c"]),
        ValidationError,
        None,
        "domain.supports.<id>.breaks must be strictly increasing.",
        id="breaks_not_increasing",
    ),
    pytest.param(
        lambda: BandsOptions(kind="generated_bands", breaks=[0.5, 0.5], labels=["a", "b", "c"]),
        ValidationError,
        None,
        "domain.supports.<id>.breaks cannot contain duplicates.",
        id="breaks_duplicated",
    ),
    pytest.param(
        lambda: BandsOptions(kind="generated_bands", breaks=[0.5], labels=["a"]),
        ValidationError,
        None,
        "domain.supports.<id>.labels length must be len(breaks) + 1.",
        id="labels_wrong_length",
    ),
    pytest.param(
        lambda: BandsOptions(kind="generated_bands", breaks=[1.5], labels=["a", "b"]),
        ValidationError,
        None,
        "Relative generated_bands breaks must lie strictly between 0 and 1.",
        id="relative_break_out_of_range",
    ),
    pytest.param(
        lambda: BandsOptions(
            kind="generated_bands", coordinate_mode="absolute", breaks=[-5.0], labels=["a", "b"]
        ),
        ValidationError,
        None,
        "Absolute generated_bands breaks must be > 0.",
        id="absolute_break_negative",
    ),
    pytest.param(
        lambda: RingsOptions(kind="generated_rings", radii=[0.5, 0.2], labels=["a", "b", "c"]),
        ValidationError,
        None,
        "domain.supports.<id>.radii must be strictly increasing.",
        id="radii_not_increasing",
    ),
]


@pytest.mark.parametrize(("build", "error", "code", "start"), OPTIONS)
def test_an_options_refusal(build, error, code, start):
    with pytest.raises(error) as raised:
        build()
    assert start in str(raised.value)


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


DIRECT = [
    pytest.param(
        lambda: si_value("K", 1e3, "m/s"),
        ValueError,
        None,
        "hydraulic conductivity (id='K') value 1000.0 outside [1e-14, 100.0] m/s",
        id="k_above_bounds",
    ),
    pytest.param(
        lambda: si_value("Sy", 2.0, ""),
        ValueError,
        None,
        "specific yield (id='Sy') value 2.0 outside [1e-06, 1.0] -",
        id="sy_above_one",
    ),
    pytest.param(
        lambda: si_value("angle2", 100.0, ""),
        ValueError,
        None,
        "rise of the first K axis above the horizontal in degrees (id='angle2') value 100.0 "
        "outside [-90.0, 90.0] -",
        id="angle2_out_of_range",
    ),
    pytest.param(
        lambda: si_value("Ss", 1e-5, "m/s"),
        ValueError,
        None,
        "unit 'm/s' is a velocity unit, not inverse_length",
        id="ss_wrong_unit_kind",
    ),
    pytest.param(
        lambda: check_params(["K", "K"], {}),
        ValueError,
        None,
        "flow.param_list cannot contain duplicate parameter ids",
        id="duplicate_param_list",
    ),
    pytest.param(
        lambda: check_params(["K"], {"K33": _k_param(value=1e-6), "K": _k_param(value=1e-5)}),
        ValueError,
        None,
        "flow.param.K33 is now flow.param.Kv",
        id="retired_id",
    ),
    pytest.param(
        lambda: check_params(["K"], {"Kz": _k_param(value=1e-6), "K": _k_param(value=1e-5)}),
        ValueError,
        None,
        "flow.param.Kz has never been read by a solver",
        id="never_read_id",
    ),
    pytest.param(
        lambda: check_params(["K", "Sy"], {"K": _k_param(value=1e-5)}),
        ValueError,
        None,
        "flow.param_list declares ids without payload in flow.param: Sy",
        id="param_list_without_payload",
    ),
    pytest.param(
        lambda: check_params(["K"], {"K": _k_param(value=1e-5), "Sy": _k_param(value=0.1)}),
        ValueError,
        None,
        "flow.param contains ids not declared in flow.param_list: Sy",
        id="payload_without_list_entry",
    ),
    pytest.param(
        lambda: check_params(
            ["K"],
            {
                "K": ParamOptions.model_validate(
                    {"field": {"id": "Kv", "kind": "homogeneous", "value": 1e-5}}
                )
            },
        ),
        ValueError,
        None,
        "flow.param.K.field.id must match section key 'K', got 'Kv'",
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
        "Generated bands breaks must lie strictly inside the domain x extent",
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
        "Generated rings radii must lie strictly inside the largest inscribed circle",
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
        "Generated rings center must lie strictly inside the domain extent",
        id="center_outside",
    ),
    pytest.param(
        lambda: k33_of(np.ones((1, 1)), np.ones((1, 1)), 2.0),
        ConfigError,
        "E101",
        "a per-cell Kv field and a non-unit vertical anisotropy ratio vka=2.0 both set",
        id="kv_and_vka",
    ),
    pytest.param(
        lambda: k33_of(np.ones((1, 1)), None, 0.0),
        ConfigError,
        "E101",
        "vka must be > 0, got 0.0. Write a positive ratio",
        id="vka_zero",
    ),
    pytest.param(
        lambda: overrides({"K": np.ones((1, 1))}, {"K_22": 1.0}),
        ValueError,
        None,
        "Runtime property override(s) K_22 name no flow property.",
        id="unknown_override",
    ),
    pytest.param(
        lambda: overrides({"K": np.ones((2, 3))}, {"K": np.ones(4)}),
        ValueError,
        None,
        "Hydraulic runtime override has incompatible size. Expected scalar, surface size 3, "
        "or full size 6; got shape (4,).",
        id="override_bad_size",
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
        "The map 'm' holds a value at or below zero under 1 cell(s), and a geometric mean",
        id="geometric_mean_of_non_positive",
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
        "The mesh engine 'voronoi' gives its zone to 1 cell(s), but that zone is the majority "
        "zone of spatial support 's' on only 0.0% of them",
        id="engine_zone_disagrees",
    ),
]


@pytest.mark.parametrize(("build", "error", "code", "start"), DIRECT)
def test_a_direct_refusal(build, error, code, start):
    with pytest.raises(error) as raised:
        build()
    if code is None:
        assert str(raised.value).startswith(start)
    else:
        assert raised.value.code == code
        assert str(raised.value).startswith(f"HMPY.{code}: " + start)


def _column(nlay: int, n: int, k: float = 0.0) -> tuple[Column, dict]:
    column = Column(
        ground=np.full(n, 10.0),
        top=np.full(n, 10.0),
        botm=np.full((nlay, n), 10.0 - 5.0 * (np.arange(nlay) + 1)[:, None]),
        idomain=np.ones((nlay, n), dtype=int),
    )
    params = {"K": _k_param(value=k)}
    return column, params


def test_positive_k_refused_on_an_active_cell():
    # A map with nodata over half the cells leaves them at 0, and an active cell refuses it.
    values = np.array([[1e-5, 1e-5], [-9999.0, -9999.0]])
    raster = Raster(
        values=values,
        transform=(10.0, 0.0, X0, 0.0, -10.0, Y0 + 20.0),
        crs="EPSG:2154",
        nodata=-9999.0,
    )
    params = {"K": ParamOptions.model_validate({"field": {"kind": "raster", "map": "m"}})}
    column, _ = _column(1, 4, k=1e-5)
    with pytest.raises(SolverError) as raised:
        map_properties(params, ["K"], _quad_grid(), column, maps={"m": raster})
    assert raised.value.code == "E405"
    assert str(raised.value).startswith(
        "HMPY.E405: K is zero, negative or not finite on 2 of 4 active cell(s) (2 zero, 0 not finite)."
    )


def test_missing_zone_key_refused():
    grid = _quad_grid()
    options = BandsOptions(
        kind="generated_bands",
        coordinate_mode="absolute",
        breaks=[X0 + 12.0],
        labels=["west", "east"],
    )
    supports = {"k_bands": build_support("k_bands", options, BOUNDS)}
    params = {
        "K": ParamOptions.model_validate(
            {
                "field": {
                    "kind": "heterogeneous",
                    "values": {"west": 1e-5},
                    "field_spatial_id": "k_bands",
                }
            }
        )
    }
    column, _ = _column(1, 4, k=1e-5)
    with pytest.raises(ConfigError) as raised:
        map_properties(params, ["K"], grid, column, supports=supports)
    assert raised.value.code == "E101"
    assert str(raised.value).startswith(
        "HMPY.E101: Field parameter 'K' has no value for zone key(s) east of spatial support 'k_bands'."
    )


def test_raster_map_not_loaded_refused():
    from hydromodpy.model.properties import ParamOptions as P

    params = {"K": P.model_validate({"field": {"kind": "raster", "map": "m"}})}
    column, _ = _column(1, 4, k=1e-5)
    with pytest.raises(ConfigError) as raised:
        map_properties(params, ["K"], _quad_grid(), column, maps={})
    assert raised.value.code == "E101"
    assert str(raised.value).startswith(
        "HMPY.E101: flow.param.K reads the map 'm', and none was loaded."
    )


def test_angle_with_a_depth_profile_rule():
    flow = type("Flow", (), {})()
    flow.param = {
        "angle1": ParamOptions.model_validate(
            {
                "field": {"kind": "homogeneous", "value": 30.0},
                "field_vertical_profile": {"kind": "exponential", "characteristic_depth": 10.0},
            }
        )
    }
    message = RULES["refuse_an_angle_with_a_depth_profile"][1](flow)
    assert message.startswith(
        "flow.param.angle1 has a vertical profile, which would scale the angle with depth."
    )


def test_property_maps_rule():
    flow = type("Flow", (), {})()
    flow.param = {"K": ParamOptions.model_validate({"field": {"kind": "raster", "map": "m"}})}
    data = type("Data", (), {})()
    data.property_map = None
    message = RULES["refuse_property_maps_that_do_not_match"][1](flow, data)
    assert message.startswith(
        "flow.param.K reads the map(s) ['m'], and [data.property_map] declares none."
    )
