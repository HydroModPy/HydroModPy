"""Hydraulic properties, spatial supports, raster zonal means, and Hypothesis invariants."""

from __future__ import annotations

import warnings
from types import SimpleNamespace

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from hydromodpy.grid import Grid
from hydromodpy.model.column import (
    Column,
    ConstantThickness,
    FlatSubstratum,
    RasterSubstratum,
)
from hydromodpy.model.layers import Layers
from hydromodpy.model.profile import VerticalProfile, layer_depths, vertical_factor
from hydromodpy.model.properties import (
    RULES,
    Heterogeneous,
    ParamOptions,
    check_params,
    declared_values,
    k33_of,
    map_properties,
    si_value,
    with_transient_storage,
    zone_values,
)
from hydromodpy.model.raster import raster_cells
from hydromodpy.model.supports import (
    BandsOptions,
    RingsOptions,
    build_support,
    support_contacts,
    vector_contacts,
    vector_zones,
    zone_fractions,
)
from hydromodpy.terrain.dem import Raster

X0, Y0 = 351_234.5, 6_789_012.25
BOUNDS = (X0, Y0, X0 + 20.0, Y0 + 20.0)


def quad_grid() -> Grid:
    """Four 10 m x 10 m square cells anchored at (X0, Y0)."""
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


def test_vertical_profile_laws():
    depths = np.array([0.0, 5.0, 15.0, 60.0, 1000.0])
    exp_floor = VerticalProfile(kind="exponential", characteristic_depth=15.0, min_factor=2e-4)
    np.testing.assert_allclose(
        vertical_factor(exp_floor, depths), np.maximum(np.exp(-depths / 15.0), 2e-4)
    )
    tab_lin = VerticalProfile(kind="tabulated", depths=[0.0, 10.0, 40.0], factors=[1.0, 0.5, 0.1])
    np.testing.assert_allclose(
        vertical_factor(tab_lin, depths), [1.0, 0.75, 0.5 - 0.4 * (5.0 / 30.0), 0.1, 0.1]
    )
    tab_step = VerticalProfile(
        kind="tabulated", depths=[0.0, 10.0, 40.0], factors=[1.0, 0.5, 0.1], interpolation="step"
    )
    np.testing.assert_array_equal(vertical_factor(tab_step, depths), [1.0, 1.0, 0.5, 0.1, 0.1])


def test_layer_depths_and_graded_decay():
    interfaces = np.array([[150.0, 100.0, 250.0], [140.0, 90.0, 240.0], [130.0, 80.0, 230.0]])
    np.testing.assert_allclose(
        layer_depths(VerticalProfile(), interfaces), [[5, 5, 5], [15, 15, 15]]
    )
    np.testing.assert_allclose(
        layer_depths(VerticalProfile(depth_at="top"), interfaces), [[0, 0, 0], [10, 10, 10]]
    )
    np.testing.assert_allclose(
        layer_depths(VerticalProfile(depth_at="surface_then_base"), interfaces),
        [[0, 0, 0], [20, 20, 20]],
    )
    graded = VerticalProfile(
        kind="exponential",
        characteristic_depth=5.0,
        characteristic_depth_high=50.0,
        ground_low=100.0,
        ground_high=200.0,
    )
    # At ground 100 -> L=5 m; at 150 -> L=27.5 m; at 250 (>= 200) -> L=50 m.
    expected_lengths = np.array([27.5, 5.0, 50.0])
    mid_depths = np.array([[5.0], [15.0]])
    np.testing.assert_allclose(
        vertical_factor(graded, layer_depths(graded, interfaces)),
        np.exp(-mid_depths / expected_lengths[None, :]),
    )


@given(
    k0=st.floats(min_value=1e-10, max_value=1e-1),
    dc=st.floats(min_value=1.0, max_value=500.0),
    min_factor=st.one_of(st.none(), st.floats(min_value=1e-4, max_value=0.5)),
    thickness=st.floats(min_value=5.0, max_value=300.0),
    nlay=st.integers(min_value=2, max_value=10),
)
@settings(max_examples=50)
def test_property_exponential_k_decay_is_positive_and_monotone(k0, dc, min_factor, thickness, nlay):
    """Exponential depth decay yields strictly positive K decreasing monotonically with depth."""
    grid = quad_grid()
    ground = np.full(grid.n_cells, 100.0)
    botm = ground[None, :] - np.linspace(thickness / nlay, thickness, nlay)[:, None]
    col = Column(ground=ground, top=ground, botm=botm, idomain=np.ones((nlay, grid.n_cells), int))
    profile = VerticalProfile(kind="exponential", characteristic_depth=dc, min_factor=min_factor)
    params = {
        "K": ParamOptions(
            field={"kind": "homogeneous", "value": k0}, field_vertical_profile=profile
        )
    }
    # Guard against physical lower bound 1e-14 m/s when deep decay is extreme.
    if k0 * max(float(np.exp(-thickness / dc)), min_factor or 0.0) < 1e-13:
        return
    out = map_properties(params, ["K"], grid, col)["K"]
    assert np.all(out > 0.0)
    assert np.all(np.diff(out, axis=0) <= 1e-15)


@given(
    constant=st.floats(min_value=1e-8, max_value=1e3),
    mean=st.sampled_from(["arithmetic", "geometric", "harmonic"]),
)
@settings(max_examples=40, deadline=None)  # the first example reads cold imports
def test_property_zonal_mean_of_constant_raster_equals_constant(constant, mean):
    """Any generalized mean (arithmetic, geometric, harmonic) of a constant raster is that constant."""
    raster = Raster(
        values=np.full((4, 4), constant, dtype=float),
        transform=(5.0, 0.0, X0, 0.0, -5.0, Y0 + 20.0),
        crs="EPSG:2154",
        nodata=-9999.0,
    )
    got = raster_cells(quad_grid(), raster, mean=mean, name="const")
    np.testing.assert_allclose(got, constant, rtol=1e-12)


@pytest.mark.parametrize(
    ("pid", "raw", "unit", "expected"),
    [
        ("K", 1.0, "m/day", 1.0 / 86400.0),
        ("K", "8e-6 m/s", "", 8e-6),
        ("Ss", 1e-6, "cm-1", 1e-4),
        ("Sy", 0.12, "", 0.12),
        ("angle1", 30.0, "", 30.0),
    ],
)
def test_si_value(pid, raw, unit, expected):
    assert si_value(pid, raw, unit) == pytest.approx(expected)


def test_zone_fractions_bands_and_rings():
    grid = quad_grid()
    bands = BandsOptions(
        kind="generated_bands",
        axis="x",
        coordinate_mode="absolute",
        breaks=[X0 + 12.0],
        labels=["west", "east"],
    )
    frac = zone_fractions(grid, build_support("k_bands", bands, BOUNDS))
    assert frac.keys == ("west", "east")
    np.testing.assert_allclose(frac.values.sum(axis=1), 1.0)
    # Cells 0 and 2 lie wholly west of X0 + 12; cells 1 and 3 span [X0 + 10, X0 + 20].
    np.testing.assert_array_equal(frac.values[[0, 2]], [[1.0, 0.0], [1.0, 0.0]])
    assert 0.15 < frac.values[1, 0] < 0.30 and frac.values[1, 0] == frac.values[3, 0]

    rings = RingsOptions(
        kind="generated_rings",
        coordinate_mode="absolute",
        radii=[6.0],
        labels=["in", "out"],
        center_x=X0 + 10.0,
        center_y=Y0 + 10.0,
    )
    rfrac = zone_fractions(grid, build_support("k_rings", rings, BOUNDS))
    # All four cells are symmetric around the centre (X0 + 10, Y0 + 10); analytical area share is pi*6^2 / 400.
    np.testing.assert_allclose(rfrac.values.sum(axis=1), 1.0)
    np.testing.assert_allclose(rfrac.values[:, 0], rfrac.values[0, 0])
    assert rfrac.values[0, 0] == pytest.approx(np.pi * 36.0 / 400.0, abs=0.02)


def test_raster_cells_mean_ordering_and_exact_cell_values():
    """On positive non-constant cells, harmonic < geometric < arithmetic and each matches closed form."""
    raster = Raster(
        values=np.arange(1.0, 17.0).reshape(4, 4),
        transform=(5.0, 0.0, X0, 0.0, -5.0, Y0 + 20.0),
        crs="EPSG:2154",
        nodata=-9999.0,
    )
    grid = quad_grid()
    arith = raster_cells(grid, raster, mean="arithmetic", name="k_map")
    geom = raster_cells(grid, raster, mean="geometric", name="k_map")
    harm = raster_cells(grid, raster, mean="harmonic", name="k_map")
    assert np.all(harm < geom) and np.all(geom < arith)
    # Bottom-left cell covers pixels [9, 10, 13, 14] -> arithmetic mean = 11.5.
    np.testing.assert_allclose(arith, [11.5, 13.5, 3.5, 5.5])
    np.testing.assert_allclose(geom[0], (9.0 * 10.0 * 13.0 * 14.0) ** 0.25)
    np.testing.assert_allclose(harm[0], 4.0 / (1 / 9 + 1 / 10 + 1 / 13 + 1 / 14))


def test_support_contacts_bands_and_rings():
    bands = BandsOptions(
        kind="generated_bands",
        coordinate_mode="absolute",
        breaks=[50.0, 120.0],
        labels=["a", "b", "c"],
    )
    blines = support_contacts(bands, (0.0, 0.0, 200.0, 100.0))
    assert list(zip(blines.zone_left, blines.zone_right)) == [("a", "b"), ("b", "c")]
    assert [list(line.coords) for line in blines.lines] == [
        [(50.0, 0.0), (50.0, 100.0)],
        [(120.0, 0.0), (120.0, 100.0)],
    ]
    rings = RingsOptions(
        kind="generated_rings",
        coordinate_mode="absolute",
        radii=[20.0, 40.0],
        labels=["in", "mid", "out"],
    )
    rlines = support_contacts(rings, (0.0, 0.0, 100.0, 100.0))
    assert len(rlines.lines) == 2 and rlines.lines[0].is_closed
    assert rlines.lines[0].length == pytest.approx(2.0 * np.pi * 20.0, rel=1e-3)


def test_vector_contacts_of_two_polygons_sharing_an_edge():
    """Two geology polygons sharing the edge x = 50 give one contact line on that edge."""
    from shapely.geometry import box

    zones = vector_zones(
        "geo", [box(0.0, 0.0, 50.0, 100.0), box(50.0, 0.0, 100.0, 100.0)], ["a", "b"], ("a", "b")
    )
    lines = vector_contacts(zones)
    assert len(lines.lines) == 1
    assert sorted((lines.zone_left[0], lines.zone_right[0])) == ["a", "b"]
    assert lines.lines[0].length == pytest.approx(100.0)
    assert {tuple(c) for c in lines.lines[0].coords} == {(50.0, 0.0), (50.0, 100.0)}


def test_k_profile_on_few_layers_warns_with_the_transmissivity_error():
    """A K profile on fewer than 5 layers warns with the layered-transmissivity error in per cent."""
    profile = VerticalProfile(kind="exponential", characteristic_depth=10.0)
    flow = SimpleNamespace(
        param={
            "K": ParamOptions(
                field={"kind": "homogeneous", "value": 1e-4}, field_vertical_profile=profile
            )
        }
    )
    rule = RULES["warn_a_k_profile_on_few_layers"][1]
    # 3 layers over 50 m with a 10 m decay length: hand value -10.7 %.
    domain = SimpleNamespace(layers=Layers(nlay=3), depth_model=ConstantThickness(thickness=50.0))
    with pytest.warns(UserWarning, match=r"off by -10\.7 %"):
        assert rule(flow, domain) is None
    # One layer at water-table depth H/d = 2.5: hand value -22.0 %.
    domain = SimpleNamespace(layers=Layers(nlay=1), depth_model=ConstantThickness(thickness=25.0))
    with pytest.warns(UserWarning, match=r"off by -22\.0 %"):
        assert rule(flow, domain) is None
    # A floor at 0.5: one layer reads 0.5 on 50 m (25), the integral is
    # 10 * 0.5 + 0.5 * (50 - 10 ln 2) = 26.534, so -5.8 %.
    floored = VerticalProfile(kind="exponential", characteristic_depth=10.0, min_factor=0.5)
    floored_flow = SimpleNamespace(
        param={
            "K": ParamOptions(
                field={"kind": "homogeneous", "value": 1e-4}, field_vertical_profile=floored
            )
        }
    )
    domain = SimpleNamespace(layers=Layers(nlay=1), depth_model=ConstantThickness(thickness=50.0))
    with pytest.warns(UserWarning, match=r"off by -5\.8 %"):
        rule(floored_flow, domain)
    # Five layers, or no profile: no warning, and the rule never refuses.
    domain = SimpleNamespace(layers=Layers(nlay=5), depth_model=ConstantThickness(thickness=50.0))
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert rule(flow, domain) is None
    assert caught == []
    no_profile = SimpleNamespace(
        param={"K": ParamOptions(field={"kind": "homogeneous", "value": 1e-4})}
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert rule(no_profile, domain) is None
    assert caught == []


EXPONENTIAL = {"kind": "exponential", "characteristic_depth": 10.0}
CONSTANT = ConstantThickness(thickness=50.0)
SURFACES = Layers(genmtd_lay="surfaces", layer=[{"name": "a", "depth": 5.0}, {"name": "b"}])


@pytest.mark.parametrize(
    ("profile", "layers", "depth_model"),
    [
        ({**EXPONENTIAL, "characteristic_depth_high": 40.0, "ground_low": 0.0, "ground_high": 30.0},
         Layers(nlay=3), CONSTANT),
        ({"kind": "tabulated", "depths": [0.0, 10.0], "factors": [1.0, 1.0]}, Layers(nlay=2), CONSTANT),
        (EXPONENTIAL, Layers(nlay=2), FlatSubstratum(substratum_elevation=0.0)),
        (EXPONENTIAL, Layers(nlay=1), RasterSubstratum()),
        (EXPONENTIAL, SURFACES, CONSTANT),
    ],
    ids=["graded", "tabulated", "flat_depth", "raster_depth", "surfaces"],
)  # fmt: skip
def test_no_number_when_the_configuration_does_not_fix_the_error(profile, layers, depth_model):
    flow = SimpleNamespace(
        param={
            "K": ParamOptions(
                field={"kind": "homogeneous", "value": 1e-4},
                field_vertical_profile=VerticalProfile(**profile),
            )
        }
    )
    domain = SimpleNamespace(layers=layers, depth_model=depth_model)
    with pytest.warns(UserWarning, match="Use at least 5 layers") as caught:
        RULES["warn_a_k_profile_on_few_layers"][1](flow, domain)
    assert "%" not in str(caught[0].message)


@pytest.mark.parametrize(
    ("k", "kv", "vka", "expected"),
    [(2.0, None, 1.0, 2.0), (2.0, None, 4.0, 0.5), (2.0, np.array([3.0]), 1.0, np.array([3.0]))],
)
def test_k33_of(k, kv, vka, expected):
    np.testing.assert_array_equal(k33_of(np.asarray(k), kv, vka), np.asarray(expected))


def test_csv_zones_check_params_and_transient_storage(scratch):
    path = scratch / "k.csv"
    path.write_text("zone_key,value\na,1e-5 m/s\nb,2e-5\n", encoding="utf-8")
    field = Heterogeneous(
        kind="heterogeneous", values_source="csv", values_csv_file=path, field_spatial_id="s"
    )
    assert zone_values("K", field) == {"a": 1e-5, "b": 2e-5}

    param = {"K": ParamOptions.model_validate({"field": {"kind": "homogeneous", "value": 1e-5}})}
    assert check_params([], param) == ["K"]
    param_list, params = with_transient_storage(["K"], param)
    assert param_list == ["K", "Sy", "Ss"]
    assert params["Sy"].field.value == 0.05 and params["Ss"].field.value == 1e-5


def test_declared_values_are_those_before_the_vertical_profile():
    decay = {"kind": "exponential", "characteristic_depth": 15.0}
    zones = {"kind": "heterogeneous", "field_spatial_id": "geology", "unit": "m/s"}
    declared = declared_values(
        {
            "K": ParamOptions.model_validate(
                {"field": {"value": "4.32 m/d"}, "field_vertical_profile": decay}
            ),
            "Kv": ParamOptions.model_validate(
                {"field": {**zones, "values": {"a": 1e-6, "b": 2e-6}}}
            ),
            "Sy": ParamOptions.model_validate({"field": {"kind": "raster", "map": "porosity"}}),
        }
    )
    assert declared["K"] == {"catchment": pytest.approx(5e-5, rel=1e-15)}
    assert declared["Kv"] == {"a": 1e-6, "b": 2e-6}
    assert np.isnan(declared["Sy"]["catchment"])
