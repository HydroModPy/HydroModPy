"""Port of the annex export formats: the STAC and PROV views of the run itself.

`variable = "run"` is a kind of its own, beside `mesh`: it only describes the run, so
time, space, statistic and layer are refused, and no built-in format holds it. The two
formats that hold it live in the annex and register on the export port like a plugin
does; this file builds the registry the same way (`freeze` of the built-ins plus the two
`Format`s), so the test does not depend on the entry points of the environment.

One STAC Item and one PROV document are written for the run of
`tests.unit.run_folders`, read back with pystac and json, and checked for the required
keys, the WGS84 footprint, the projection extension, the assets with the sha256 of the
seal, the licence and the author of the study, and the absence of any absolute path of
the machine.
"""

from __future__ import annotations

import json

import numpy as np
import pytest

from hydromodpy.config.load import load
from hydromodpy.errors import ConfigError
from hydromodpy.pipeline.run import run as play
from hydromodpy.registry import freeze
from hydromodpy.runs import FORMATS
from hydromodpy.runs.export import check, export, kind_of
from hydromodpy_annex.export.prov import PROV
from hydromodpy_annex.export.stac import STAC, collection
from tests.small_project import small_file
from tests.unit.run_folders import make_run

ANNEX = freeze({**FORMATS, "stac": STAC, "prov": PROV})
"""The registry the entry points of the annex give once they are installed."""

STUDY_CONFIG = """\
[run]
name = "demo"
start = 2002-01-01
end = 2002-12-31
step = "1 month"
regime = "transient"

[study]
title = "A hand-made run for the tests of runs/"
creators = ["Doe, Jane"]
license = "https://creativecommons.org/licenses/by/4.0/"
"""

STEADY = """\
[run]
name = "steady"

[site]
crs = "EPSG:2154"
synthetic = { size = [100, 100], cells = [5, 5], shape = "flat", base_elevation = 20 }

[model]
thickness = "10 m"
K = "1e-4 m/s"
drain = true
recharge = "1 mm/day"
"""

REFUSED_KEYS = {
    "time": "first",
    "period": ("2002-01-01", "2002-03-31"),
    "space": "catchment",
    "every": "month",
    "statistic": "sum",
    "layer": 0,
}


@pytest.fixture
def run(scratch):
    return make_run(scratch)


@pytest.fixture
def annex(monkeypatch):
    """Serve the two annex formats, as `registry.with_plugins` does with their entry points."""
    monkeypatch.setattr("hydromodpy.runs.export.FORMATS", ANNEX)


@pytest.fixture
def without_annex(monkeypatch):
    """Serve the built-in formats only, as when the annex is not installed."""
    builtins = freeze({k: v for k, v in FORMATS.items() if k not in ("stac", "prov")})
    monkeypatch.setattr("hydromodpy.runs.export.FORMATS", builtins)
    return builtins


def _iso(stamp: np.datetime64) -> str:
    """A datetime64[s] as the ISO 8601 UTC text STAC asks for."""
    return f"{np.datetime64(stamp, 's')}Z"


# -- the kind `run` on the door ---------------------------------------------------------------


def test_the_run_is_a_kind_of_its_own_beside_the_mesh():
    assert kind_of("run") == "run"
    assert kind_of("mesh") == "mesh"


@pytest.mark.parametrize(("key", "value"), sorted(REFUSED_KEYS.items()))
def test_the_run_refuses_time_space_statistic_and_layer(key, value):
    with pytest.raises(ConfigError, match=f"drop {key}"):
        check({"variable": "run", "format": "stac", key: value})


def test_a_builtin_format_refuses_the_run(annex):
    with pytest.raises(ConfigError, match="holds mesh, not a run"):
        check({"variable": "run", "format": "msh"})


def test_without_the_annex_the_refusals_say_where_the_formats_come_from(without_annex):
    with pytest.raises(ConfigError, match="unknown format 'stac'.*hydromodpy_annex"):
        check({"variable": "run", "format": "stac"})
    with pytest.raises(ConfigError, match="annex hydromodpy_annex"):
        check({"variable": "run"})


def test_with_the_annex_a_missing_format_names_the_formats_that_hold_the_run(annex):
    with pytest.raises(ConfigError, match=r"formats that hold it \(prov, stac\)"):
        check({"variable": "run"})


# -- the STAC Item ----------------------------------------------------------------------------


def test_stac_writes_one_item_of_the_run(run, annex):
    paths = export(run, {"variable": "run", "format": "stac"})
    assert paths == [run.path / "exports" / "demo.json"]
    item = json.loads(paths[0].read_text(encoding="utf-8"))
    assert item["type"] == "Feature"
    assert item["stac_version"].startswith("1.")
    assert item["id"] == run.run_id
    for key in ("properties", "assets", "links", "bbox", "geometry"):
        assert key in item
    bounds = np.asarray(run.dataset()["time_bounds"].values).astype("datetime64[s]")
    assert item["properties"]["start_datetime"] == _iso(bounds[0, 0])
    assert item["properties"]["end_datetime"] == _iso(bounds[-1, 1])
    assert any("projection" in url for url in item["stac_extensions"])
    assert item["properties"]["proj:code"] == "EPSG:2154"


def test_the_footprint_is_the_catchment_polygon_in_wgs84(run, annex):
    from pyproj import Transformer

    export(run, {"variable": "run", "format": "stac"})
    item = json.loads((run.path / "exports" / "demo.json").read_text(encoding="utf-8"))
    # the catchment of the test run is the box (0, 0, 30, 20) in EPSG:2154
    project = Transformer.from_crs("EPSG:2154", "EPSG:4326", always_xy=True).transform
    corners = [project(0.0, 0.0), project(30.0, 0.0), project(0.0, 20.0), project(30.0, 20.0)]
    lons = [c[0] for c in corners]
    lats = [c[1] for c in corners]
    assert item["geometry"]["type"] == "Polygon"
    assert item["bbox"] == pytest.approx([min(lons), min(lats), max(lons), max(lats)])
    ring = item["geometry"]["coordinates"][0]
    assert len(ring) >= 4
    assert -180 <= min(lons) and max(lons) <= 180
    assert -90 <= min(lats) and max(lats) <= 90


def test_the_assets_carry_the_media_type_the_role_and_the_sha256_of_the_seal(run, annex):
    export(run, {"variable": "run", "format": "stac"})
    item = json.loads((run.path / "exports" / "demo.json").read_text(encoding="utf-8"))
    assets = item["assets"]
    assert {"fields.zarr", "config.toml", "manifest.json", "exports", *run.tables()} <= set(assets)
    seal = run.manifest()["content"]
    for name in run.tables():
        asset = assets[name]
        assert asset["href"] == f"../tables/{name}.parquet"
        assert asset["type"] == "application/vnd.apache.parquet"
        assert asset["roles"] == ["data"]
        assert asset["file:checksum"] == "1220" + seal[f"tables/{name}.parquet"]["sha256"]
    zarr = assets["fields.zarr"]
    assert zarr["href"] == "../fields.zarr"
    assert zarr["type"] == "application/vnd.zarr"
    assert len(zarr["file:checksum"]) == 4 + 64  # the multihash prefix and the digest
    assert assets["config.toml"]["file:checksum"] == "1220" + seal["config.toml"]["sha256"]
    assert assets["config.toml"]["roles"] == ["metadata"]
    # the exports and the manifest are never sealed, so the seal has no digest for them
    assert "file:checksum" not in assets["exports"]
    assert "file:checksum" not in assets["manifest.json"]


def test_the_item_round_trips_through_pystac(run, annex):
    pystac = pytest.importorskip("pystac")
    out = export(run, {"variable": "run", "format": "stac"})[0]
    item = pystac.Item.from_file(out)
    assert item.id == run.run_id
    assert item.geometry is not None and item.bbox is not None
    assert set(item.assets) >= {"fields.zarr", "config.toml"}
    assert item.common_metadata.start_datetime is not None
    assert item.common_metadata.end_datetime is not None


def test_the_licence_and_the_author_of_the_study(scratch, monkeypatch, annex):
    monkeypatch.setattr("tests.unit.run_folders.CONFIG", STUDY_CONFIG)
    run = make_run(scratch)
    out = export(run, {"variable": "run", "format": "stac"})[0]
    item = json.loads(out.read_text(encoding="utf-8"))
    assert item["properties"]["license"] == "CC-BY-4.0"
    links = {link["rel"]: link["href"] for link in item["links"]}
    assert links["license"] == "https://creativecommons.org/licenses/by/4.0/"
    out = export(run, {"variable": "run", "format": "prov"})[0]
    doc = json.loads(out.read_text(encoding="utf-8"))
    graph = {node["@id"]: node for node in doc["@graph"]}
    assert graph["#agent/author"]["name"] == "Doe, Jane"
    assert {"@id": "#agent/author"} in graph["#activity/solve"]["prov:wasAssociatedWith"]


# -- the PROV document ------------------------------------------------------------------------


def test_prov_writes_the_lineage_of_the_run(run, annex):
    paths = export(run, {"variable": "run", "format": "prov"})
    assert paths == [run.path / "exports" / "demo.jsonld"]
    doc = json.loads(paths[0].read_text(encoding="utf-8"))
    assert doc["@context"]["prov"] == "http://www.w3.org/ns/prov#"
    graph = {node["@id"]: node for node in doc["@graph"]}
    activity = graph["#activity/solve"]
    assert activity["@type"] == "prov:Activity"
    assert activity["prov:startedAtTime"] == run.outcome()["started_at"]
    assert activity["prov:endedAtTime"] == run.outcome()["ended_at"]
    assert activity["hydromodpy:binaries"] == (run.provenance().get("binaries") or {})
    software = graph["#agent/hydromodpy"]
    assert software["@type"] == "prov:SoftwareAgent"
    assert software["softwareVersion"] == run.provenance()["hydromodpy"]["version"]
    results = graph["#result/fields.zarr"]
    assert results["prov:wasGeneratedBy"] == {"@id": "#activity/solve"}
    assert len(results["sha256"]) == 64  # the digest of the seal
    assert graph["#entity/run"]["prov:wasGeneratedBy"] == {"@id": "#activity/solve"}
    json.loads(json.dumps(doc))  # a JSON-LD document serializes


# -- the collection of a campaign --------------------------------------------------------------


def test_collection_writes_one_collection_of_several_runs(scratch, annex):
    pystac = pytest.importorskip("pystac")
    first = make_run(scratch, name="first")
    second = make_run(scratch, name="second")
    folder = scratch / "campaign"
    written = collection([first, second], folder)
    assert written[0] == folder / "collection.json"
    assert sorted(p.name for p in written[1:]) == sorted(
        f"{r.run_id}.json" for r in (first, second)
    )
    coll = json.loads((folder / "collection.json").read_text(encoding="utf-8"))
    assert coll["type"] == "Collection"
    items = [link["href"] for link in coll["links"] if link["rel"] == "item"]
    assert sorted(items) == sorted(f"{r.run_id}.json" for r in (first, second))
    back = pystac.Collection.from_file(folder / "collection.json")
    assert back.id == coll["id"]
    interval = coll["extent"]["temporal"]["interval"][0]
    assert interval[0] is not None and interval[1] is not None
    item = json.loads((folder / f"{first.run_id}.json").read_text(encoding="utf-8"))
    assert item["collection"] == coll["id"]
    assert any(link["rel"] == "collection" for link in item["links"])
    assert item["assets"]["fields.zarr"]["href"] == "../runs/first/fields.zarr"
    pystac.Item.from_file(folder / f"{first.run_id}.json")


# -- privacy and the record --------------------------------------------------------------------


def test_no_absolute_path_of_the_machine_is_written(run, annex, scratch):
    paths = export(run, {"variable": "run", "format": "stac"})
    paths += export(run, {"variable": "run", "format": "prov"})
    paths += collection([run], scratch / "one")
    for path in paths:
        text = path.read_text(encoding="utf-8")
        assert str(scratch) not in text
        assert "/home/" not in text
        document = json.loads(text)
        for link in document.get("links", []):
            assert not link["href"].startswith("/")
        for asset in document.get("assets", {}).values():
            assert not asset["href"].startswith("/")


def test_the_request_is_listed_in_the_index_and_the_seal_holds(run, annex):
    export(run, {"variable": "run", "format": "stac"})
    index = json.loads((run.path / "exports" / "index.json").read_text(encoding="utf-8"))
    assert index["exports"][-1]["request"]["variable"] == "run"
    assert index["exports"][-1]["files"][0]["path"] == "exports/demo.json"
    assert run.problems() == []


def test_the_run_method_exports_the_run_itself(run, annex):
    assert run.export("run", format="prov") == [run.path / "exports" / "demo.jsonld"]


def test_a_steady_run_of_a_synthetic_site_has_no_place_and_no_period(annex, scratch):
    done = play(load(small_file(scratch, STEADY)))
    (file,) = done.export("run", format="stac")
    item = json.loads(file.read_text())
    assert item["geometry"] is None and "bbox" not in item
    assert "proj:code" not in item["properties"]
    assert item["properties"]["datetime"][:10] == done.outcome()["started_at"][:10]
    assert "start_datetime" not in item["properties"]


def test_a_run_without_place_or_date_does_not_widen_a_collection(run, annex, scratch):
    steady = play(load(small_file(scratch, STEADY)))
    alone = json.loads(collection([run], scratch / "one")[0].read_text())["extent"]
    both = json.loads(collection([run, steady], scratch / "two")[0].read_text())["extent"]
    assert both == alone and alone["spatial"]["bbox"][0] != [-180.0, -90.0, 180.0, 90.0]
    whole = json.loads(collection([steady], scratch / "world")[0].read_text())["extent"]
    assert whole["spatial"]["bbox"][0] == [-180.0, -90.0, 180.0, 90.0]
