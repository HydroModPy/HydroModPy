"""Hydraulic properties: profile, supports, raster maps and the mapping, against v2 numbers and the oracle.

Expected numbers were computed once with the v2 (`PYTHONPATH=~/.cache/hmp-frozen/74654eb1d`,
`vertical_factor`, `layer_profile_depths`, `FieldParam`, `zone_fractions`, `raster_cells`,
`support_contacts` of the same small inputs) and pasted here. The oracle rows feed the column
and the mesh of the v2 run and compare `hmp|flow_properties|*` array by array.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest
from pydantic import TypeAdapter

from hydromodpy.grid import Grid
from hydromodpy.model.column import Column
from hydromodpy.model.profile import VerticalProfile, layer_depths, vertical_factor
from hydromodpy.model.properties import (
    Heterogeneous,
    ParamOptions,
    check_params,
    k33_of,
    map_properties,
    overrides,
    si_value,
    with_transient_storage,
    zone_values,
)
from hydromodpy.model.raster import raster_cells
from hydromodpy.model.supports import (
    BandsOptions,
    RingsOptions,
    SupportOptions,
    build_support,
    support_contacts,
    zone_fractions,
)
from hydromodpy.terrain.dem import Raster

X0, Y0 = 351_234.5, 6_789_012.25
BOUNDS = (X0, Y0, X0 + 20.0, Y0 + 20.0)


def quad_grid() -> Grid:
    """Four square cells of 10 m at (X0, Y0), as the v2 test meshes build them."""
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


DEPTHS = np.array([0.0, 5.0, 15.0, 60.0, 1000.0])

FACTOR_ROWS = [
    pytest.param(
        VerticalProfile(kind="exponential", characteristic_depth=15.0, min_factor=2e-4),
        [
            1.0,
            7.1653131057378927e-01,
            3.6787944117144233e-01,
            1.8315638888734179e-02,
            2.0000000000000001e-04,
        ],
        id="exponential_min_factor",
    ),
    pytest.param(
        VerticalProfile(kind="exponential", characteristic_depth=10.0),
        [
            1.0,
            6.0653065971263342e-01,
            2.2313016014842982e-01,
            2.4787521766663585e-03,
            3.7200759760208361e-44,
        ],
        id="exponential",
    ),
    pytest.param(
        VerticalProfile(kind="tabulated", depths=[0.0, 10.0, 40.0], factors=[1.0, 0.5, 0.1]),
        [1.0, 0.75, 0.43333333333333335, 0.1, 0.1],
        id="tabulated_linear",
    ),
    pytest.param(
        VerticalProfile(
            kind="tabulated",
            depths=[0.0, 10.0, 40.0],
            factors=[1.0, 0.5, 0.1],
            interpolation="step",
        ),
        [1.0, 1.0, 0.5, 0.1, 0.1],
        id="tabulated_step",
    ),
]


@pytest.mark.parametrize(("profile", "expected"), FACTOR_ROWS)
def test_vertical_factor(profile, expected):
    np.testing.assert_array_equal(vertical_factor(profile, DEPTHS), np.asarray(expected))


INTERFACES = np.array([[150.0, 100.0, 250.0], [140.0, 90.0, 240.0], [130.0, 80.0, 230.0]])

DEPTH_ROWS = [
    pytest.param(VerticalProfile(), [[5.0, 5.0, 5.0], [15.0, 15.0, 15.0]], "middle", id="middle"),
    pytest.param(
        VerticalProfile(depth_at="top"), [[0.0, 0.0, 0.0], [10.0, 10.0, 10.0]], "middle", id="top"
    ),
    pytest.param(
        VerticalProfile(depth_at="surface_then_base"),
        [[0.0, 0.0, 0.0], [20.0, 20.0, 20.0]],
        "middle",
        id="surface_then_base",
    ),
    pytest.param(
        VerticalProfile(
            kind="exponential",
            characteristic_depth=5.0,
            characteristic_depth_high=50.0,
            ground_low=100.0,
            ground_high=200.0,
        ),
        [[0.9090909090909091, 5.0, 0.5], [2.727272727272727, 15.0, 1.5]],
        "graded",
        id="graded",
    ),
]


@pytest.mark.parametrize(("profile", "expected", "_"), DEPTH_ROWS)
def test_layer_depths(profile, expected, _):
    np.testing.assert_array_equal(layer_depths(profile, INTERFACES), np.asarray(expected))


def test_graded_factor():
    profile = VerticalProfile(
        kind="exponential",
        characteristic_depth=5.0,
        characteristic_depth_high=50.0,
        ground_low=100.0,
        ground_high=200.0,
    )
    expected = np.array(
        [
            [0.8337529180751806, 0.36787944117144233, 0.9048374180359595],
            [0.5795782787848095, 0.049787068367863944, 0.7408182206817179],
        ]
    )
    np.testing.assert_array_equal(
        vertical_factor(profile, layer_depths(profile, INTERFACES)), expected
    )


SI_ROWS = [
    pytest.param("K", 1.0, "m/day", 1.1574074074074073e-05, id="k_m_per_day"),
    pytest.param("K", "8e-6 m/s", "", 8e-06, id="k_inline_unit"),
    pytest.param("Ss", 1e-6, "cm-1", 9.999999999999999e-05, id="ss_cm_minus_1"),
    pytest.param("Sy", 0.12, "", 0.12, id="sy"),
    pytest.param("angle1", 30.0, "", 30.0, id="angle"),
]


@pytest.mark.parametrize(("pid", "raw", "unit", "expected"), SI_ROWS)
def test_si_value(pid, raw, unit, expected):
    assert si_value(pid, raw, unit) == expected


def test_zone_fractions_bands():
    grid = quad_grid()
    options = BandsOptions(
        kind="generated_bands",
        axis="x",
        coordinate_mode="absolute",
        breaks=[X0 + 12.0],
        labels=["west", "east"],
    )
    fractions = zone_fractions(grid, build_support("k_bands", options, BOUNDS))
    assert fractions.keys == ("west", "east")
    np.testing.assert_array_equal(
        fractions.values, np.array([[1.0, 0.0], [0.25, 0.75], [1.0, 0.0], [0.25, 0.75]])
    )


def test_zone_fractions_rings():
    grid = quad_grid()
    options = RingsOptions(
        kind="generated_rings",
        coordinate_mode="absolute",
        radii=[6.0],
        labels=["in", "out"],
        center_x=X0 + 10.0,
        center_y=Y0 + 10.0,
    )
    fractions = zone_fractions(grid, build_support("k_rings", options, BOUNDS))
    np.testing.assert_array_equal(fractions.values, np.full((4, 2), [0.296875, 0.703125])[:, :])


MAP = Raster(
    values=np.arange(1.0, 17.0).reshape(4, 4),
    transform=(5.0, 0.0, X0, 0.0, -5.0, Y0 + 20.0),
    crs="EPSG:2154",
    nodata=-9999.0,
)

RASTER_ROWS = [
    pytest.param("arithmetic", [11.5, 13.5, 3.5, 5.5], id="arithmetic"),
    pytest.param(
        "geometric",
        [11.313017901789479, 13.341242958971106, 2.78315768371374, 5.091459790043662],
        id="geometric",
    ),
    pytest.param(
        "harmonic",
        [11.127717391304346, 13.183520599250937, 2.142857142857143, 4.699300699300699],
        id="harmonic",
    ),
]


@pytest.mark.parametrize(("mean", "expected"), RASTER_ROWS)
def test_raster_cells(mean, expected):
    np.testing.assert_array_equal(
        raster_cells(quad_grid(), MAP, mean=mean, name="k_map"), np.asarray(expected)
    )


def test_support_contacts_bands():
    options = BandsOptions(
        kind="generated_bands",
        coordinate_mode="absolute",
        breaks=[50.0, 120.0],
        labels=["a", "b", "c"],
    )
    lines = support_contacts(options, (0.0, 0.0, 200.0, 100.0))
    assert list(zip(lines.zone_left, lines.zone_right)) == [("a", "b"), ("b", "c")]
    assert [list(line.coords) for line in lines.lines] == [
        [(50.0, 0.0), (50.0, 100.0)],
        [(120.0, 0.0), (120.0, 100.0)],
    ]


def test_support_contacts_rings():
    options = RingsOptions(
        kind="generated_rings",
        coordinate_mode="absolute",
        radii=[20.0, 40.0],
        labels=["in", "mid", "out"],
    )
    lines = support_contacts(options, (0.0, 0.0, 100.0, 100.0))
    assert list(zip(lines.zone_left, lines.zone_right)) == [("in", "mid"), ("mid", "out")]
    assert len(lines.lines) == 2
    assert lines.lines[0].is_closed
    assert lines.lines[0].length == pytest.approx(2.0 * np.pi * 20.0, rel=1e-3)


K33_ROWS = [
    pytest.param(2.0, None, 1.0, 2.0, id="vka_one"),
    pytest.param(2.0, None, 4.0, 0.5, id="k_over_vka"),
    pytest.param(2.0, np.array([3.0]), 1.0, np.array([3.0]), id="kv_field"),
]


@pytest.mark.parametrize(("k", "kv", "vka", "expected"), K33_ROWS)
def test_k33_of(k, kv, vka, expected):
    np.testing.assert_array_equal(k33_of(np.asarray(k), kv, vka), np.asarray(expected))


def test_overrides_scalar_and_surface():
    props = {"K": np.full((2, 3), 1e-5), "K33": np.full((2, 3), 1e-6)}
    out = overrides(props, {"K": 2e-5, "Sy": np.arange(3.0)})
    assert out["K"][0, 0] == 2e-5 and out["K33"][0, 0] == 1e-6
    np.testing.assert_array_equal(out["Sy"], np.vstack([np.arange(3.0), np.arange(3.0)]))


def test_zone_values_from_csv(scratch):
    path = scratch / "k.csv"
    path.write_text("zone_key,value\na,1e-5 m/s\nb,2e-5\n", encoding="utf-8")
    field = Heterogeneous(
        kind="heterogeneous",
        values_source="csv",
        values_csv_file=path,
        field_spatial_id="s",
    )
    assert zone_values("K", field) == {"a": 1e-5, "b": 2e-5}


def test_check_params_reads_the_table_keys_when_the_list_is_empty():
    param = {"K": ParamOptions.model_validate({"field": {"kind": "homogeneous", "value": 1e-5}})}
    assert check_params([], param) == ["K"]


def test_with_transient_storage_adds_sy_ss():
    param = {"K": ParamOptions.model_validate({"field": {"kind": "homogeneous", "value": 1e-5}})}
    param_list, params = with_transient_storage(["K"], param)
    assert param_list == ["K", "Sy", "Ss"]
    assert params["Sy"].field.value == 0.05 and params["Ss"].field.value == 1e-5


# Oracle runs of the v2: the mapped properties against `hmp|flow_properties|*`.

ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases"
)
HELPERS = (
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/work/L03/shared"
)
CASES = [
    "projects/example_04/nancon_intermittence_mf6",
    "projects/xt3d_tilted_tensor/tilted",
    "projects/lake_island/a6_lake_and_wall",
    "projects/regression_fast_mf6/example_12_launcher_fast",
    "validation/boussinesq_circular_island_piecewise_k_2d__modflow6_voronoi_generated",
    "validation/boussinesq_divide_fixed_head_piecewise_k_1d__modflow6_voronoi",
    "validation/k_tensor_tilted_section_2d__modflow6",
]
SIDECAR = {
    "hydraulic_conductivity": "K",
    "hydraulic_conductivity_k33": "K33",
    "specific_yield": "Sy",
    "specific_storage": "Ss",
    "hydraulic_conductivity_k22": "K22",
    "conductivity_tensor_angle1": "angle1",
    "conductivity_tensor_angle2": "angle2",
    "conductivity_tensor_angle3": "angle3",
}


@pytest.mark.parametrize("case", CASES)
def test_map_properties_equals_the_oracle(case, tmp_path):
    snap = ORACLE / case
    if not (snap / "inputs.npz").exists() or not Path(HELPERS).exists():
        pytest.skip("oracle snapshot or helpers missing")
    sys.path.insert(0, HELPERS)
    import tomllib

    from oracle_case import config, grid_of, inputs

    arrays = inputs(snap)
    grid = grid_of(snap)
    cfg = config(snap)
    flow = cfg["flow"]
    params = {pid: ParamOptions.model_validate(p) for pid, p in flow.get("param", {}).items()}
    param_list = list(flow.get("param_list", []))
    if (
        flow.get("flow_regime", "transient") == "transient"
        and params
        and {"Sy", "Ss"} - set(params)
    ):
        param_list, params = with_transient_storage(param_list, params)
    param_list = check_params(param_list, params)
    adapter = TypeAdapter(SupportOptions)
    syn = cfg.get("geographic", {}).get("synthetic", {}).get("grid", {})
    x0, y0 = float(syn.get("xmin", 0.0)), float(syn.get("ymin", 0.0))
    bounds = (
        x0,
        y0,
        x0 + float(syn.get("length_x", 610.0)),
        y0 + float(syn.get("length_y", 610.0)),
    )
    supports = {
        sid: build_support(sid, adapter.validate_python(raw), bounds)
        for sid, raw in cfg.get("domain", {}).get("supports", {}).items()
    }
    column = Column(
        ground=arrays["hmp/ground/ground"],
        top=arrays["mf6/gwf6/disv/top"],
        botm=arrays["mf6/gwf6/disv/botm"],
        idomain=arrays["mf6/gwf6/disv/idomain"],
    )
    out = map_properties(params, param_list, grid, column, supports=supports, maps={}, vka=1.0)
    compared = 0
    for key, name in SIDECAR.items():
        reference = arrays.get(f"hmp/flow_properties/{key}")
        if reference is None:
            continue
        got = out.get(name, np.zeros_like(reference))
        np.testing.assert_array_equal(
            np.asarray(got, dtype=np.float64), reference.astype(np.float64), err_msg=key
        )
        compared += 1
    assert compared >= 4
