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
V2_KEYS = """
    crossings_bdtopo crossings_file crossings_roe crossings_url curve_number_file
    curve_number_land_cover curve_number_ocsge curve_number_url curve_number_worldcover
    dem_bdalti dem_file dem_rgealti dem_url etp_explore2 etp_file etp_sim2 etp_url
    geology_brgm_1m geology_brgm_50k geology_file geology_url humidity_file humidity_sim2
    humidity_url hydrography_bdtopage hydrography_euhydro hydrography_file hydrography_osm
    hydrography_url hydrometry_file hydrometry_hubeau impervious_file impervious_ocsge
    impervious_url impervious_worldcover infiltration_ratio_file infiltration_ratio_ocsge
    infiltration_ratio_url intermittency_file intermittency_hubeau lake_abacus_file
    lake_abacus_url lake_bathymetry_file lake_bathymetry_url lake_geometry_file
    lake_geometry_url lake_inflow_file lake_levels_file lake_outflow_file lake_withdrawal_file
    layer_base_file layer_base_url oceanic_constant oceanic_file oceanic_shom piezometry_file
    piezometry_hubeau precipitation_explore2 precipitation_file precipitation_sim2
    precipitation_url property_map_file radiation_file radiation_sim2 radiation_url
    recharge_explore2 recharge_file recharge_sim2 recharge_synthetic recharge_url
    runoff_explore2 runoff_file runoff_sim2 runoff_url soil_capacity_file soil_capacity_url
    soil_moisture_file soil_moisture_sim2 soil_moisture_url substratum_file substratum_url
    temperature_file temperature_sim2 temperature_url water_quality_file water_quality_hubeau
    wind_file wind_sim2 wind_url
""".split()


def test_the_sources_are_the_89_keys_of_the_v2():
    assert len(V2_KEYS) == 89
    assert sorted(SOURCES) == sorted(V2_KEYS)


@pytest.mark.parametrize("key", sorted(SOURCES))
def test_a_source_belongs_to_a_section(key):
    assert callable(SOURCES[key])
    assert any(key.startswith(section + "_") for section in SECTIONS)


@pytest.mark.parametrize("section", sorted(SECTIONS))
def test_a_section_forbids_extra_keys(section):
    cls = SECTIONS[section]
    assert issubclass(cls, BaseModel)
    assert cls.model_config.get("extra") == "forbid"


def tiny_dem(path):
    z = np.arange(20, dtype=np.float32).reshape(4, 5)
    write_raster(path, Raster(z, (25.0, 0.0, 1000.0, 0.0, -25.0, 2000.0), "EPSG:2154", -9999.0))
    return z


def test_a_workspace_file_is_read_offline(scratch):
    folder = scratch / "data" / "dem"
    folder.mkdir(parents=True)
    z = tiny_dem(folder / "dem.tif")
    call = Call.bounded(scratch)  # no host: the read must not touch the network
    spec = DemData.model_validate({"sources": [{"source": "file", "path": "workspace:dem.tif"}]})
    request = Request(variable="dem", folder=folder)
    loaded = SOURCES["dem_file"](spec.sources[0], request, call)
    assert np.array_equal(loaded.rasters[0].values, z)
    assert loaded.state == "raw"


def test_a_workspace_name_stays_in_its_folder(scratch):
    with pytest.raises(ConfigError) as caught:
        input_path("workspace:../x.tif", "dem", Call.local(scratch))
    assert caught.value.code == "E101"
    assert input_path("a/b.tif", "dem", Call.local(scratch)) == scratch.resolve() / "a" / "b.tif"


def test_an_external_source_is_served(monkeypatch):
    ep = metadata.EntryPoint("dem_mine", "hydromodpy.data.dem:dem_file", "hydromodpy.data.source")
    monkeypatch.setattr(registry, "entry_points", lambda group: [ep])
    assert registry.with_plugins("data.source", SOURCES)["dem_mine"] is SOURCES["dem_file"]
