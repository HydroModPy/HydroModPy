"""Port of the data sources: the 89 keys of the v2, their sections, a file read offline."""

from __future__ import annotations

from importlib import metadata

import numpy as np
import pytest
from pydantic import BaseModel

from hydromodpy import registry
from hydromodpy.call import Call
from hydromodpy.data import SECTIONS, SOURCES
from hydromodpy.data.dem import DemData
from hydromodpy.data.source import Request, input_path
from hydromodpy.errors import ConfigError
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.products import write_raster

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


def tiny_dem(path):
    z = np.arange(20, dtype=np.float32).reshape(4, 5)
    write_raster(path, Raster(z, (25.0, 0.0, 1000.0, 0.0, -25.0, 2000.0), "EPSG:2154", -9999.0))
    return z


def test_a_file_of_the_data_root_is_read_offline(scratch):
    folder = scratch / "data" / "dem"
    folder.mkdir(parents=True)
    z = tiny_dem(folder / "dem.tif")
    call = Call.bounded(scratch)  # no host: the read must not touch the network
    spec = DemData.model_validate(
        {"sources": [{"source": "file", "path": "data:data/dem/dem.tif"}]}
    )
    request = Request(variable="dem", folder=folder)
    loaded = SOURCES["dem_file"](spec.sources[0], request, call)
    assert np.array_equal(loaded.rasters[0].values, z)
    assert loaded.state == "raw"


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
