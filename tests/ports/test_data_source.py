"""Port of the data sources: the 89 keys of the v2, their sections, a file read offline."""

from __future__ import annotations

import logging
import os
import signal
from datetime import datetime
from importlib import metadata
from pathlib import Path

import numpy as np
import pytest
from pydantic import BaseModel, ValidationError

from hydromodpy import registry
from hydromodpy.call import Call
from hydromodpy.config.schema import project_class
from hydromodpy.data import SECTIONS, SOURCES, stations
from hydromodpy.data.dem import DemData
from hydromodpy.data.options import data_class
from hydromodpy.data.source import Request, input_path
from hydromodpy.errors import ConfigError, DataError
from hydromodpy.pipeline.prepare import prepare
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.products import write_raster
from tests.small_project import small


def _process_state() -> dict[str, object]:
    """What rule 15 forbids a data source to alter in its process."""
    return {
        "cwd": str(Path.cwd()),
        "environ": dict(os.environ),
        "signals": {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)},
        "root_handlers": list(logging.root.handlers),
    }


# The keys of the v2 registry (REF data/source/registry.py, _BUILTIN_PATHS), 89 in 32 sections.
KINDS_OF_A_FILE_OR_A_URL = (
    "dem", "geology", "hydrography", "crossings", "soil_capacity", "impervious", "curve_number",
    "infiltration_ratio", "lake_geometry", "lake_bathymetry", "lake_abacus", "maps",
)  # fmt: skip


@pytest.mark.parametrize("kind", KINDS_OF_A_FILE_OR_A_URL)
def test_a_map_or_a_table_is_read_from_a_file_and_from_a_url(kind):
    assert {f"{kind}_file", f"{kind}_url"} <= set(SOURCES)


@pytest.mark.parametrize("key", sorted(SOURCES))
def test_a_source_belongs_to_a_section(key):
    assert callable(SOURCES[key])
    assert any(key.startswith(kind + "_") for kind in (*SECTIONS, "maps"))


@pytest.mark.parametrize("section", sorted(SECTIONS))
def test_a_section_forbids_extra_keys(section):
    cls = SECTIONS[section]
    assert issubclass(cls, BaseModel)
    assert cls.model_config.get("extra") == "forbid"
    for field_name, info in cls.model_fields.items():
        assert info.description and info.description.strip(), f"{section}.{field_name}"
    with pytest.raises(ValidationError):
        cls.model_validate({"no_such_key_xyz": 1})


def tiny_dem(path):
    z = np.arange(20, dtype=np.float32).reshape(4, 5)
    write_raster(path, Raster(z, (25.0, 0.0, 1000.0, 0.0, -25.0, 2000.0), "EPSG:2154", -9999.0))
    return z


def test_a_file_of_the_data_root_is_read_offline(scratch):
    import rasterio  # noqa: F401

    folder = scratch / "data" / "dem"
    folder.mkdir(parents=True)
    z = tiny_dem(folder / "dem.tif")
    call = Call.bounded(scratch)  # no host: the read must not touch the network
    spec = DemData.model_validate(
        {"sources": [{"source": "file", "path": "data:data/dem/dem.tif"}]}
    )
    request = Request(variable="dem", folder=folder)
    before = _process_state()
    loaded = SOURCES["dem_file"](spec.sources[0], request, call)
    assert _process_state() == before
    assert np.array_equal(loaded.rasters[0].values, z)
    assert loaded.state == "raw"


def test_a_missing_file_and_a_blocked_network_source_are_refused(scratch):
    spec = DemData.model_validate({"sources": [{"source": "file", "path": "data:missing.tif"}]})
    with pytest.raises(DataError) as missing:
        SOURCES["dem_file"](
            spec.sources[0], Request(variable="dem", folder=scratch), Call.bounded(scratch)
        )
    assert missing.value.code == "E200"

    spec_hb = stations.DischargeHubeau(source="hubeau", stations=["J000000001"], product="QmM")
    req_hb = Request(
        variable="discharge",
        folder=scratch / "discharge",
        start=datetime(2020, 1, 1),
        end=datetime(2020, 1, 2),
    )
    with pytest.raises(ConfigError) as blocked:
        SOURCES["discharge_hubeau"](spec_hb, req_hb, Call.bounded(scratch))
    assert blocked.value.code == "E107"


def test_a_network_source_plays_a_recorded_answer_offline(scratch, monkeypatch):
    import requests

    class Reply:
        def __init__(self, payload):
            self.status_code, self.payload, self.headers = 200, payload, {}

        def json(self):
            return self.payload

        def close(self):
            pass

    def fake_request(self, method, url, **kw):
        if url.endswith("/stations"):
            return Reply(
                {
                    "data": [
                        {
                            "code_station": "J000000001",
                            "longitude_station": -1.2,
                            "latitude_station": 48.4,
                        }
                    ]
                }
            )
        if url.endswith("/obs_elab"):
            return Reply(
                {
                    "data": [
                        {
                            "code_station": "J000000001",
                            "date_obs_elab": "2020-01-01",
                            "resultat_obs_elab": 5000.0,
                        }
                    ]
                }
            )
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(requests.Session, "request", fake_request)
    call = Call.bounded(scratch, hosts=("hubeau.eaufrance.fr",))
    spec = stations.DischargeHubeau(source="hubeau", stations=["J000000001"], product="QmM")
    req = Request(
        variable="discharge",
        folder=scratch / "discharge",
        start=datetime(2020, 1, 1),
        end=datetime(2020, 1, 2),
    )
    before = _process_state()
    (rec,) = SOURCES["discharge_hubeau"](spec, req, call).records
    assert _process_state() == before
    assert rec.values.tolist() == [5.0]
    assert (rec.variable, rec.unit) == ("discharge", "m3/s")


@pytest.mark.parametrize("given", ["data:../x.tif", "data:", "workspace:dem.tif"])
def test_a_data_path_stays_under_the_data_root(scratch, given):
    with pytest.raises(ConfigError) as caught:
        input_path(given, "dem", Call.local(scratch))
    assert caught.value.code == "E101"
    assert input_path("a/b.tif", "dem", Call.local(scratch)) == scratch.resolve() / "a" / "b.tif"


def test_an_external_source_is_served(monkeypatch):
    ep = metadata.EntryPoint("dem_mine", "hydromodpy.data.dem:dem_file", "hydromodpy.data.source")
    monkeypatch.setattr(registry, "entry_points", lambda group: [ep])
    assert registry.with_plugins("data.source", SOURCES)["dem_mine"] is SOURCES["dem_file"]


@pytest.fixture
def installed(monkeypatch):
    """Entry points of `hydromodpy.data.source`, and the project classes built with them."""

    def install(*targets: tuple[str, str]) -> None:
        eps = [metadata.EntryPoint(n, v, "hydromodpy.data.source") for n, v in targets]
        monkeypatch.setattr(
            registry, "entry_points", lambda group: eps if group == "data.source" else []
        )
        data_class.cache_clear()
        project_class.cache_clear()

    yield install
    monkeypatch.undo()
    data_class.cache_clear()
    project_class.cache_clear()


def test_a_project_names_a_plugin_source_and_its_options_are_read(scratch, installed):
    shipped = SECTIONS["sea_level"].source_names()
    installed(("sea_level_flat_tide", "tests.ports.outside_source:sea_level_flat_tide"))
    project = small(scratch, 'data.sea_level={ source = "flat_tide", value = 1.5 }')
    loaded = prepare(project, until="data").step.loaded["sea_level"]
    assert loaded.records[0].values.tolist() == [1.5]
    with pytest.raises(ConfigError, match="value"):
        small(scratch, 'data.sea_level={ source = "flat_tide" }')
    # the sources the library ships are still there
    assert small(scratch, "data.sea_level={ source = 'constant', value = 1.0 }")
    assert SECTIONS["sea_level"].source_names() == shipped


def test_a_plugin_source_without_options_warns_and_cannot_be_named(scratch, installed):
    installed(("dem_mine", "hydromodpy.data.dem:dem_file"))
    with pytest.warns(UserWarning, match="dem_mine.*options"):
        with pytest.raises(ConfigError, match="unknown source 'mine'"):
            small(scratch, "data.dem={ source = 'mine' }")
