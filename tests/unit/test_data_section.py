"""[data]: the three forms of a kind, the closure, and what the model reads but nobody wrote."""

from __future__ import annotations

from datetime import date

import numpy as np
import pytest
import xarray as xr

from hydromodpy.call import Call
from hydromodpy.config.load import load
from hydromodpy.data import climate
from hydromodpy.data.source import Request
from hydromodpy.errors import ConfigError, DataError

SITE = "[site.synthetic]\n"


def project(folder, body: str):
    path = folder / "project.toml"
    path.write_text(SITE + body)
    return load(path)


@pytest.mark.parametrize(
    ("body", "source", "name"),
    [
        ('[data]\ndischarge = "hubeau"\n', "hubeau", None),
        ('[data]\ndischarge = "gauge.csv"\n', "file", "gauge.csv"),
        ('[data.discharge]\npath = "obs"\n', "file", "obs"),
        ('[data.discharge]\nsources = ["hubeau"]\n', "hubeau", None),
    ],
)
def test_the_forms_of_a_kind(scratch, body, source, name):
    (entry,) = project(scratch, body).data.discharge.sources
    assert entry.source == source
    assert name is None or entry.path.name == name


def test_the_keys_of_the_section_stay_beside_the_one_source(scratch):
    section = project(
        scratch, '[data.discharge]\nsource = "hubeau"\nstart = "2001-02-03"\n'
    ).data.discharge
    assert (section.start, section.end) == (date(2001, 2, 3), None)


def test_a_map_is_named_and_read_by_url(scratch):
    data = project(
        scratch, '[data.maps.k]\nurl = "https://example.org/k.tif"\nunit = "m/day"\n'
    ).data
    assert (data.maps["k"].source, data.maps["k"].unit) == ("url", "m/day")
    assert data.declared_kinds() == ()


@pytest.mark.parametrize(
    ("closure", "station", "factor"),
    [
        ('"gauge"', "gauge", None),
        ('"J0014010"', "J0014010", None),
        ('{ station = "J0014010", start = "2001-01-01" }', "J0014010", None),
        ("{ factor = 1.2 }", "gauge", 1.2),
    ],
)
def test_the_forms_of_the_closure(scratch, closure, station, factor):
    body = f'[data]\nrecharge = "sim2"\ndischarge = "hubeau"\nclosure = {closure}\n[model]\ndrain = true\n'
    spec = project(scratch, body).data.closure
    assert (spec.station, spec.factor) == (station, factor)


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ('[data]\ndischarge = "nowhere"\n', "nowhere.*file, hubeau"),
        ('[data]\nrecharge = "sim2"\nclosure = { start = "2002-01-01", end = "2001-01-01" }\n', "start <= end"),
        ('[data.recharge]\nformula = "turc"\n', "reads precipitation"),
        ("[model.lakes.pond]\nbed_leakance = 1e-6\ninitial_stage = 10.0\n", "lake_geometry"),
        ('[model.boundaries.ocean]\nlevel = "mean"\n', "sea_level"),
        ('[data]\nrecharge = "sim2"\nclosure = "gauge"\n', "write .data. discharge"),
        ('[data]\ndischarge = "hubeau"\nclosure = "gauge"\n', "write .data. recharge"),
        ('[data]\nrecharge = "sim2"\nclosure = { factor = 1.0, start = "2001-01-01" }\n', "start goes with station, not with factor"),
        ('[data.pet]\nformula = "oudin"\n', "temperature"),
        ('[data.recharge]\nformula = "nothing"\n', "nothing"),
        ('[model]\nK = { zones = "geology", values = { a = 1e-5 } }\n', "write .data. geology"),
    ],
)  # fmt: skip
def test_a_refused_data_section(scratch, body, match):
    with pytest.raises(ConfigError, match=match):
        project(scratch, body)


@pytest.mark.parametrize(("variable", "read"), [("etp", True), (None, False)])
def test_the_variable_of_a_netcdf_is_named(scratch, variable, read):
    path = scratch / "pet.nc"
    cube = xr.DataArray(
        np.ones((1, 2, 2)),
        dims=("time", "y", "x"),
        coords={"time": [np.datetime64("2001-01-01")], "y": [0.0, 1.0], "x": [0.0, 1.0]},
        attrs={"units": "mm/day", "_FillValue": -9999.0},
    )
    xr.Dataset({"etp": cube}, attrs={"crs": "EPSG:2154"}).to_netcdf(path)
    spec = climate.PetData.model_validate({"sources": [{"path": str(path), "variable": variable}]})
    call = Call.local(scratch)
    ask = lambda: climate.SOURCES["pet_file"](spec.sources[0], Request("pet", scratch), call)  # noqa: E731
    if read:
        assert list(ask().fields[0].data_vars) == ["pet"]
    else:
        with pytest.raises(DataError, match="Set variable to one of them"):
            ask()
