"""The quantities a calibration can look for, found by their name in a project."""

from __future__ import annotations

import pytest

from hydromodpy.config.explain import explain
from hydromodpy.config.load import laid_over, load, project_of
from hydromodpy.config.quantities import quantities_of, quantity_named, refuse_another_way
from hydromodpy.errors import ConfigError, NotFoundError
from hydromodpy.pipeline.calibrate import options_of
from hydromodpy.pipeline.trial import bounds_in_si, si_at, with_values

PROJECT = """
[run]
start = 2001-01-01
end = 2002-12-31
step = "1 day"
first_period = "transient"
mode = "calibration"
[site]
name = "names"
bbox = [0.0, 0.0, 1000.0, 1000.0]
crs = "EPSG:2154"
[data]
precipitation = "sim2"
pet = "sim2"
lake_geometry = "lakes.shp"
[data.maps.ru]
path = "ru.tif"
[data.maps.k_map]
path = "k.tif"
[calibration.targets.q]
observed = "data.discharge"
metric = "nse_log"
[model]
thickness = "20 m"
"""
K = 'K = "1e-4 m/s"\n'
K_MAP = 'K = { map = "k_map", unit = "m/s" }\n'
K_ZONES = (
    'K = { zones = "rocks", unit = "m/day", values = { granite = 0.1, schist = 0.4 } }\n'
    '[model.zones.rocks]\nnames = ["granite", "schist"]\nx = ["50 %"]\n'
)
BROOK = "\n[model.streams.brook]\n"
SOIL = '[model.soil]\ncapacity = "150 mm"\n'
SOIL_MAP = '[model.soil]\ncapacity = { map = "ru" }\n'
WELL = "[model.wells.f1]\nat = [500.0, 500.0]\n"
BARRIER = '[model.barriers.fault]\nline = "f.gpkg"\ndepth = 5.0\nK = "1e-9 m/s"\nthickness = 1.0\n'


def lake(name: str) -> str:
    return f'[model.lakes.{name}]\ninitial_stage = 82.0\nbed_leakance = "1e-2 1/day"\n'


def project(tmp_path, model: str, *parameters: str):
    file = tmp_path / "project.toml"
    tables = [
        f"[calibration.parameters.{one}" for one in parameters or ("K]\nbounds = [1e-6, 1e-3]",)
    ]
    file.write_text("\n".join([PROJECT + model, *tables]))
    return load(file)


@pytest.mark.parametrize(
    ("model", "name", "key", "scale", "now"),
    [
        (K, "K", "model.K", "log", "1e-4 m/s"),
        (K + BARRIER, "K", "model.K", "log", "1e-4 m/s"),
        (K, "Sy", "model.Sy", "log", "not written"),
        (K, "thickness", "model.thickness", "log", "20 m"),
        (K + SOIL, "capacity", "model.soil.capacity", "linear", "150 mm"),
        (K + SOIL, "transit_time", "model.soil.transit_time", "linear", "0 days"),
        (K + lake("a"), "bed_leakance", "model.lakes.a.bed_leakance", "log", "1.15741e-07 1/s"),
        (K + BROOK, "bed_incision", "model.streams.brook.bed_incision", "linear", "0.5 m"),
    ],
)
def test_a_name_finds_its_quantity(tmp_path, model, name, key, scale, now):
    found = quantity_named(project(tmp_path, model), name)

    assert (found.key, found.scale, found.now) == (key, scale, now)


@pytest.mark.parametrize(
    ("model", "name", "part"),
    [
        (K + SOIL, "RU", "did you mean capacity (model.soil.capacity)?"),
        (K + SOIL, "capacite", "did you mean capacity"),
        (K, "capacity", "names no quantity of this project"),
        (
            K + lake("pond") + lake("dam"),
            "bed_leakance",
            'names 2 quantities of this project, write key = "model.lakes.pond.bed_leakance" or '
            'key = "model.lakes.dam.bed_leakance"',
        ),
    ],
)
def test_a_name_is_never_guessed(tmp_path, model, name, part):
    with pytest.raises(ConfigError) as refusal:
        quantity_named(project(tmp_path, model), name)

    assert part in str(refusal.value)


@pytest.mark.parametrize(
    ("model", "key", "part"),
    [
        (
            K_MAP,
            "model.K",
            'given by map = "k_map", which one value would replace: write key = "model.K.factor"',
        ),
        (K_MAP, "model.K.value", '"model.K.factor"'),
        (
            K_ZONES,
            "model.K",
            '"model.K.values.granite" or "model.K.values.schist" or "model.K.factor"',
        ),
        (K_ZONES, "model.K.values.granit", "model.K.values has no granit, did you mean granite?"),
        (K + SOIL_MAP, "model.soil.capacity", '"model.soil.capacity.mean"'),
        (
            K + lake("pond"),
            "model.lakes.pnd.bed_leakance",
            "model.lakes has no pnd, did you mean pond?",
        ),
    ],
)
def test_one_value_never_replaces_a_map_or_zones(tmp_path, model, key, part):
    with pytest.raises(ConfigError) as refusal:
        refuse_another_way(project(tmp_path, model), key)

    assert part in str(refusal.value)


@pytest.mark.parametrize(
    ("model", "key"),
    [(K_MAP, "model.K.factor"), (K_ZONES, "model.K.values.granite"), (K_ZONES, "model.K.factor")],
)
def test_a_map_and_zones_have_a_key_that_keeps_them(tmp_path, model, key):
    loaded = project(tmp_path, model)

    refuse_another_way(loaded, key)

    assert key in {q.key for q in quantities_of(loaded)}


def test_one_value_never_takes_away_the_map_of_another_key(tmp_path):
    loaded = project(tmp_path, "")
    mapped = laid_over(loaded.document, set={"model.thickness": {"map": "k_map"}})

    bounds_in_si(loaded.document, "model.bottom", ("10 m", "50 m"))
    with pytest.raises(ConfigError, match=r"model\.bottom would replace model\.thickness"):
        bounds_in_si(mapped, "model.bottom", ("10 m", "50 m"))


@pytest.mark.parametrize(
    ("model", "key", "bounds"),
    [
        ("drain = true\n", "model.drain.conductance", ("1e-5 m2/s", "1e-3 m2/s")),
        ('drain = "1e-4 m2/s"\n', "model.drain.conductance", ("1e-5 m2/s", "1e-3 m2/s")),
        (WELL + 'rate = "-10 m3/h"\n', "model.wells.f1.rate", ("-72 m3/h", "-36 m3/h")),
        (
            WELL + 'rate = { value = -10, unit = "m3/h" }\n',
            "model.wells.f1.rate",
            ("-72 m3/h", "-36 m3/h"),
        ),
    ],
)
def test_a_constant_rate_is_read_and_written_in_si(tmp_path, model, key, bounds):
    document = project(tmp_path, K + model).document

    low, high = bounds_in_si(document, key, bounds)

    si = (1e-5, 1e-3) if "drain" in key else (-0.02, -0.01)
    assert (low, high) == pytest.approx(si)
    assert si_at(project_of(with_values(document, {key: high})), key) == pytest.approx(high)


def test_the_tables_that_only_compare_methods_are_left_out(tmp_path):
    estimates = '[model.recharge_estimates]\nsoil_methods = ["fao56"]\n'
    estimates += '[model.recharge_estimates.soil]\ncapacity = "100 mm"\n'
    loaded = project(tmp_path, K + estimates)

    assert not [q for q in quantities_of(loaded) if q.name == "capacity"]


def test_a_parameter_takes_the_scale_of_its_quantity_unless_it_writes_one(tmp_path):
    loaded = project(
        tmp_path,
        K + SOIL,
        "K]\nbounds = [1e-6, 1e-3]",
        'capacity]\nbounds = ["50 mm", "300 mm"]',
        'mine]\nkey = "model.Sy"\nscale = "linear"\nbounds = [0.01, 0.2]',
    )

    found = {n: (one.key, one.scale) for n, one in options_of(loaded).parameters.items()}

    assert found == {
        "K": ("model.K", "log"),
        "capacity": ("model.soil.capacity", "linear"),
        "mine": ("model.Sy", "linear"),
    }


def test_two_parameters_never_write_the_same_key(tmp_path):
    twice = ("K]\nbounds = [1e-6, 1e-3]", 'k2]\nkey = "model.K.value"\nbounds = [1e-6, 1e-3]')

    with pytest.raises(ConfigError, match="K and k2 both write model.K, keep one"):
        options_of(project(tmp_path, K, *twice))


def test_explain_lists_the_quantities_and_finds_a_key_by_its_other_names(tmp_path):
    said = explain("calibration.parameters", project(tmp_path, K_MAP + SOIL))["quantities"]

    assert said["capacity"] == "model.soil.capacity, 150 mm"
    assert said["K"] == 'model.K, map = "k_map"'
    assert said["model.K.factor"] == "1"
    with pytest.raises(NotFoundError, match=r"did you mean model\.soil\.capacity"):
        explain("RU")
