"""Hydraulic properties, spatial supports, raster zonal means, and Hypothesis invariants."""

from __future__ import annotations

import warnings
from types import SimpleNamespace

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from shapely.geometry import box

from hydromodpy.calibration.options import CalibrationOptions
from hydromodpy.grid import Grid
from hydromodpy.model.column import Column
from hydromodpy.model.options import ModelOptions
from hydromodpy.model.profile import VerticalProfile, layer_depths, vertical_factor
from hydromodpy.model.properties import (
    RULES,
    PropertyOptions,
    PropertyValue,
    declared_values,
    k33_of,
    map_properties,
    properties_of,
    si_value,
    warn_a_storage_nobody_wrote,
    warn_an_unusual_anisotropy,
    zone_values,
)
from hydromodpy.model.raster import raster_cells
from hydromodpy.model.supports import (
    ZoneOptions,
    build_support,
    support_contacts,
    vector_contacts,
    vector_zones,
    zone_fractions,
)
from hydromodpy.runs.identity import files_named
from hydromodpy.terrain.dem import Raster
from tests.unit.test_lake_cells import column_of, quads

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
    exp_floor = VerticalProfile(depth=15.0, min_factor=2e-4)
    np.testing.assert_allclose(
        vertical_factor(exp_floor, depths), np.maximum(np.exp(-depths / 15.0), 2e-4)
    )
    tab_lin = VerticalProfile(depths=[0.0, 10.0, 40.0], factors=[1.0, 0.5, 0.1])
    np.testing.assert_allclose(
        vertical_factor(tab_lin, depths), [1.0, 0.75, 0.5 - 0.4 * (5.0 / 30.0), 0.1, 0.1]
    )
    tab_step = VerticalProfile(
        depths=[0.0, 10.0, 40.0], factors=[1.0, 0.5, 0.1], interpolation="step"
    )
    np.testing.assert_array_equal(vertical_factor(tab_step, depths), [1.0, 1.0, 0.5, 0.1, 0.1])


def test_layer_depths_and_graded_decay():
    interfaces = np.array([[150.0, 100.0, 250.0], [140.0, 90.0, 240.0], [130.0, 80.0, 230.0]])
    np.testing.assert_allclose(
        layer_depths(VerticalProfile(depth=1.0), interfaces), [[5, 5, 5], [15, 15, 15]]
    )
    np.testing.assert_allclose(
        layer_depths(VerticalProfile(depth=1.0, read_at="top"), interfaces),
        [[0, 0, 0], [10, 10, 10]],
    )
    np.testing.assert_allclose(
        layer_depths(VerticalProfile(depth=1.0, read_at="surface_then_base"), interfaces),
        [[0, 0, 0], [20, 20, 20]],
    )
    graded = VerticalProfile(depth=5.0, depth_high=50.0, ground_low=100.0, ground_high=200.0)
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
    profile = VerticalProfile(depth=dc, min_factor=min_factor)
    properties = {"K": PropertyValue(value=k0, profile=profile)}
    # Guard against physical lower bound 1e-14 m/s when deep decay is extreme.
    if k0 * max(float(np.exp(-thickness / dc)), min_factor or 0.0) < 1e-13:
        return
    out = map_properties(properties, grid, col)["K"]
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
    bands = ZoneOptions(x=[X0 + 12.0], names=["west", "east"])
    frac = zone_fractions(grid, build_support("k_bands", bands, BOUNDS))
    assert frac.keys == ("west", "east")
    np.testing.assert_allclose(frac.values.sum(axis=1), 1.0)
    # Cells 0 and 2 lie wholly west of X0 + 12; cells 1 and 3 span [X0 + 10, X0 + 20].
    np.testing.assert_array_equal(frac.values[[0, 2]], [[1.0, 0.0], [1.0, 0.0]])
    assert 0.15 < frac.values[1, 0] < 0.30 and frac.values[1, 0] == frac.values[3, 0]

    rings = ZoneOptions(radii=[6.0], names=["in", "out"], centre=(X0 + 10.0, Y0 + 10.0))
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
    bounds = (0.0, 0.0, 200.0, 100.0)
    bands = ZoneOptions(x=[50.0, 120.0], names=["a", "b", "c"])
    blines = support_contacts(build_support("b", bands, bounds), bounds)
    assert list(zip(blines.zone_left, blines.zone_right)) == [("a", "b"), ("b", "c")]
    assert [list(line.coords) for line in blines.lines] == [
        [(50.0, 0.0), (50.0, 100.0)],
        [(120.0, 0.0), (120.0, 100.0)],
    ]
    bounds = (0.0, 0.0, 100.0, 100.0)
    rings = ZoneOptions(radii=[20.0, 40.0], names=["in", "mid", "out"])
    rlines = support_contacts(build_support("r", rings, bounds), bounds)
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


def k_model(profile=None, **column) -> ModelOptions:
    return ModelOptions(K={"value": 1e-4, "profile": profile}, **column)


def test_k_profile_on_few_layers_warns_with_the_transmissivity_error():
    """A K profile on fewer than 5 layers warns with the layered-transmissivity error in per cent."""
    rule = RULES["warn_a_k_profile_on_few_layers"][1]
    # 3 layers over 50 m with a 10 m decay length: hand value -10.7 %.
    with pytest.warns(UserWarning, match=r"off by -10\.7 %"):
        assert rule(k_model({"depth": 10.0}, layers=3, thickness=50.0)) is None
    # One layer at water-table depth H/d = 2.5: hand value -22.0 %.
    with pytest.warns(UserWarning, match=r"off by -22\.0 %"):
        assert rule(k_model({"depth": 10.0}, layers=1, thickness=25.0)) is None
    # A floor at 0.5: one layer reads 0.5 on 50 m (25), the integral is
    # 10 * 0.5 + 0.5 * (50 - 10 ln 2) = 26.534, so -5.8 %.
    with pytest.warns(UserWarning, match=r"off by -5\.8 %"):
        rule(k_model({"depth": 10.0, "min_factor": 0.5}, layers=1, thickness=50.0))
    # Five layers, or no profile: no warning, and the rule never refuses.
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert rule(k_model({"depth": 10.0}, layers=5, thickness=50.0)) is None
        assert rule(k_model(layers=1, thickness=50.0)) is None
    assert caught == []


EXPONENTIAL = {"depth": 10.0}
GRADED = {**EXPONENTIAL, "depth_high": 40.0, "ground_low": 0.0, "ground_high": 30.0}
TABULATED = {"depths": [0.0, 10.0], "factors": [1.0, 1.0]}
SURFACES = {"surfaces": [{"name": "a", "depth": 5.0}, {"name": "b"}]}


@pytest.mark.parametrize(
    ("profile", "column"),
    [
        (GRADED, {"layers": 3, "thickness": 50.0}),
        (TABULATED, {"layers": 2, "thickness": 50.0}),
        (EXPONENTIAL, {"layers": 2, "bottom": 0.0}),
        (EXPONENTIAL, {"layers": 1, "bottom": {"map": "substratum"}}),
        (EXPONENTIAL, {"layers": SURFACES, "thickness": 50.0}),
    ],
    ids=["graded", "tabulated", "flat_depth", "raster_depth", "surfaces"],
)
def test_no_number_when_the_configuration_does_not_fix_the_error(profile, column):
    with pytest.warns(UserWarning, match="Use at least 5 layers") as caught:
        RULES["warn_a_k_profile_on_few_layers"][1](k_model(profile, **column))
    assert "%" not in str(caught[0].message)


@pytest.mark.parametrize(
    ("k", "kv", "vka", "expected"),
    [(2.0, None, 1.0, 2.0), (2.0, None, 4.0, 0.5), (2.0, np.array([3.0]), 1.0, np.array([3.0]))],
)
def test_k33_of(k, kv, vka, expected):
    np.testing.assert_array_equal(k33_of(np.asarray(k), kv, vka), np.asarray(expected))


def test_csv_zones_and_transient_storage(scratch):
    path = scratch / "k.csv"
    path.write_text("zone,value\na,1e-5 m/s\nb,2e-5\n", encoding="utf-8")
    assert zone_values("K", PropertyValue(zones="s", path=path)) == {"a": 1e-5, "b": 2e-5}

    options = PropertyOptions(K=1e-5)
    assert list(properties_of(options, transient=False)) == ["K"]
    found = properties_of(options, transient=True)
    assert list(found) == ["K", "Sy", "Ss"]
    assert found["Sy"].value == 0.05 and found["Ss"].value == 1e-5


def test_declared_values_are_those_before_the_vertical_profile():
    declared = declared_values(
        {
            "K": PropertyValue(value="4.32 m/d", profile=15.0),
            "Kv": PropertyValue(zones="geology", values={"a": 1e-6, "b": 2e-6}, unit="m/s"),
            "Sy": PropertyValue(map="porosity"),
        }
    )
    assert declared["K"] == {"catchment": pytest.approx(5e-5, rel=1e-15)}
    assert declared["Kv"] == {"a": 1e-6, "b": 2e-6}
    assert np.isnan(declared["Sy"]["catchment"])


def test_the_table_of_a_zonal_property_is_read_from_the_project_folder(tmp_path, monkeypatch):
    """A file of the same name where the command runs from is not the table of the project."""
    for folder, value in (("project", 1e-5), ("elsewhere", 1e-9)):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "zones.csv").write_text(f"zone,value\na,{value}\n")
    monkeypatch.chdir(tmp_path / "elsewhere")
    grid = quads(1, 3, 10.0, 10.0)
    properties = {"K": PropertyValue(zones="geo", path="zones.csv")}
    supports = {"geo": vector_zones("geo", [box(0, 0, 30, 10)], ["a"], ("a",))}
    out = map_properties(
        properties, grid, column_of(grid), supports=supports, folder=tmp_path / "project"
    )
    np.testing.assert_allclose(out["K"], 1e-5)
    declared = declared_values(properties, tmp_path / "project")
    assert declared == {"K": {"a": 1e-5}}


def test_the_table_of_a_zonal_property_is_an_input_of_the_run(tmp_path):
    (tmp_path / "zones.csv").write_text("zone,value\na,1e-5\n")
    model = ModelOptions(K={"zones": "geo", "path": "zones.csv"})
    assert files_named(model, tmp_path) == [tmp_path / "zones.csv"]


@pytest.mark.parametrize(
    ("ratio", "said"),
    [(0.1, "larger than the horizontal"), (1e6, "above 10000"), (10.0, None), (1.0, None)],
)
def test_an_unusual_anisotropy_is_said(ratio, said, recwarn):
    warn_an_unusual_anisotropy(ModelOptions(K="1e-5 m/s", K_over_Kv=ratio))
    assert len(recwarn) == (said is not None)
    assert said is None or said in str(recwarn[0].message)


@pytest.mark.parametrize(("Kv", "said"), [(1e-3, 1), (1e-5, 0), (1e-6, 0)])
def test_a_vertical_conductivity_above_the_horizontal_one_is_said(Kv, said, recwarn):
    grid = quads()
    given = {"K": PropertyValue(value=1e-5), "Kv": PropertyValue(value=Kv)}
    map_properties(given, grid, column_of(grid))
    assert len([w for w in recwarn if "Kv is above K" in str(w.message)]) == said


@pytest.mark.parametrize(
    ("model", "regime", "fitted", "said"),
    [
        ({"layers": {"n": 3}}, "transient", {}, "no Sy nor Ss"),
        ({"Sy": 0.1, "layers": {"n": 3}}, "transient", {}, "no Ss"),
        ({}, "transient", {}, "no Sy:"),
        ({"Sy": 0.1}, "transient", {}, None),
        (
            {"Sy": 0.1, "layers": {"n": 3}},
            "transient",
            {"Ss": {"bounds": ["1e-6 1/m", "1e-4 1/m"]}},
            None,
        ),
        ({"Sy": 0.1, "assumed_Ss": 1e-5, "layers": {"n": 3}}, "transient", {}, None),
        ({}, "steady", {}, None),
    ],
    ids=["none", "Ss", "one_layer", "one_layer_with_Sy", "calibrated", "accepted", "steady"],
)
def test_a_storage_nobody_wrote_is_said(model, regime, fitted, said, recwarn):
    calibration = None
    if fitted:
        target = {"b": {"metric": "mean_gap"}}
        calibration = CalibrationOptions(parameters=fitted, targets=target)
    model = ModelOptions(K="1e-5 m/s", **model)
    warn_a_storage_nobody_wrote(model, SimpleNamespace(regime=regime), calibration)
    assert len(recwarn) == (said is not None)
    assert said is None or said in str(recwarn[0].message)
