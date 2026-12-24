"""A web portal: a form gives JSON, a WCS serves the DEM, and an FTP server takes the files.

The command line is the only door: `hmp run request.json -o json`.
"""

from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path

import pytest
import rasterio

import hydromodpy
from hydromodpy.api import verbs
from hydromodpy.api.doctor import checks
from hydromodpy.call import Call
from hydromodpy.cli.main import main
from hydromodpy.config.load import load
from hydromodpy.data import cache
from hydromodpy.data.source import Request, UrlOptions, fetch_url
from hydromodpy.errors import ConfigError, DataError, NotFoundError, StoreError
from hydromodpy.pipeline.calibrate import calibrate
from hydromodpy.pipeline.run import run
from hydromodpy.runs.export import available
from tests.ftp_server import FakeFTPServer, credentials_file
from tests.map_server import map_server
from tests.small_project import TEXT, small, small_file

DEM = Path(hydromodpy.__file__).parent.parent / "examples/data/dem/DEM_nancon_50m.tif"
OUTLET = [389285.9, 6816518.7]
TIFF = {"Content-Type": "image/tiff;subtype=geotiff"}


def _dem_of(address: str) -> dict:
    """The `[data] dem` of a pinned map service, plain HTTP being refused without a digest."""
    digest = hashlib.sha256(DEM.read_bytes()).hexdigest()
    url = f"{address}/wcs?service=WCS&request=GetCoverage"
    return {"sources": [{"source": "url", "url": url, "sha256": digest}]}


def _request(folder: Path, dem: object, **tables) -> Path:
    """The request of a form that cuts a catchment: an outlet, a DEM, and no model."""
    folder.mkdir(parents=True, exist_ok=True)
    site = {"name": "nancon", "outlet": OUTLET, "snap_window": "150 m", "polygon": None}
    site["buffer"] = "10 %"
    site["streams"] = {"threshold": "1 km2"}
    document = {"run": {"name": "nancon", "until": "site"}, "site": site, "data": {"dem": dem}}
    file = folder / "request.json"
    file.write_text(json.dumps(document | tables))
    return file


def test_a_form_cuts_a_catchment_from_a_wcs_and_sends_it(scratch, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(scratch / "home"))
    server = FakeFTPServer(scratch / "ftp_root")
    (scratch / "ftp_root" / "depot").mkdir(parents=True)
    kept = scratch / "home" / ".config" / "hydromodpy"
    kept.mkdir(parents=True)
    credentials_file(kept, server.port)
    depot = f"ftp://127.0.0.1:{server.port}/depot"
    exports = [
        {"variable": ["catchment", "stream_network"], "file": "nancon.gpkg"},
        {"variable": "terrain/watershed_dem", "file": "dem.tif"},
    ]
    with map_server(DEM.read_bytes(), TIFF) as address:
        file = _request(
            scratch / "job",
            _dem_of(address),
            export=[one | {"deliver_to": [depot]} for one in exports],
        )
        assert main(["run", str(file), "-o", "json", "--allow-host", "127.0.0.1"]) == 0
    said = json.loads(capsys.readouterr().out)
    assert (said["status"], said["until"], said["cells"]) == ("completed", "site", None)
    assert said["area_km2"] == pytest.approx(64.7, abs=0.1)
    assert set(server.received) == {"depot/nancon.gpkg", "depot/dem.tif"}
    with rasterio.open(Path(said["run"]) / "exports" / "dem.tif") as cut:
        assert cut.crs.to_epsg() == 2154 and cut.width > 100


def _reached(file: Path):
    """The run of a request that may reach this machine, a private address."""
    return run(load(file), Call.bounded(file.parent, hosts=("127.0.0.1",)))


# -- the DEM of a map service ------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        TIFF,
        {"Content-Disposition": 'attachment; filename="../../cover.TIF"'},
        {"Content-Disposition": "attachment; filename=cover.tif", "Content-Type": "text/csv"},
    ],
    ids=["type", "name", "the_name_wins"],
)
def test_the_answer_names_the_format_of_a_file_without_suffix(scratch, headers):
    with map_server(DEM.read_bytes(), headers) as address:
        file = _request(scratch, _dem_of(address))
        found = _reached(file)
        (row,) = cache.scan(scratch).rows
        assert row.path.suffix == ".tif" and row.path.parent == scratch / "data" / "dem"
        assert found.raster("watershed_dem").crs == "EPSG:2154"
    # the server is gone: the cached file answers
    assert _reached(file).run_id == found.run_id


def test_a_download_an_older_version_kept_without_its_suffix_is_not_read(scratch):
    with map_server(DEM.read_bytes(), TIFF) as address:
        dem = _dem_of(address)
        digest = dem["sources"][0]["sha256"]
        (scratch / "data" / "dem").mkdir(parents=True)
        (scratch / "data" / "dem" / f"dem_url_127-0-0-1_{digest[:8]}.bin").write_bytes(
            DEM.read_bytes()
        )
        assert _reached(_request(scratch, dem)).status == "completed"


@pytest.mark.parametrize(
    ("kind", "body"),
    [
        (
            "application/xml",
            "<ServiceException code='x'>Layer <b>MNT</b> not found</ServiceException>",
        ),
        ("text/html; charset=utf-8", "<!DOCTYPE html><html><p>Layer MNT not found</p></html>"),
        ("application/json", "Layer MNT not found"),
        ("text/plain", "Layer MNT not found"),
    ],
    ids=["xml", "html", "json", "text"],
)
def test_the_message_of_a_map_service_is_shown(scratch, kind, body):
    with map_server(body.encode(), {"Content-Type": kind}) as address:
        dem = _dem_of(address)
        # the digest of the file one wanted: the message shows in the refusal of the digest
        with pytest.raises(DataError, match="E203.*starts with: Layer MNT not found"):
            _reached(_request(scratch, dem))
        dem["sources"][0]["sha256"] = hashlib.sha256(body.encode()).hexdigest()
        with pytest.raises(DataError, match="E205.*not with a file: Layer MNT not found"):
            _reached(_request(scratch, dem))
    assert not list((scratch / "data" / "dem").iterdir())


def test_gml_and_geojson_are_no_message(scratch):
    gml = b"<?xml version='1.0'?><!-- a WFS --><wfs:FeatureCollection><gml:pos>1 2</gml:pos></wfs:FeatureCollection>"
    lines = b'{"type": "FeatureCollection", "features": []}'
    for body, kind, suffix in ((gml, "text/xml", ".gml"), (lines, "application/json", ".geojson")):
        with map_server(body, {"Content-Type": kind}) as address:
            url = UrlOptions(url=f"{address}/wfs", sha256=hashlib.sha256(body).hexdigest())
            request = Request("geology", scratch / suffix[1:])
            call = Call.bounded(scratch, hosts=("127.0.0.1",))
            assert fetch_url("geology", url, request, call).suffix == suffix


# -- a run that stops before the solve --------------------------------------------------------


def _full(scratch: Path) -> Path:
    """A whole project, with an export of what only a solve gives."""
    return small_file(scratch, TEXT + '\n[[export]]\nvariable = "head"\ntime = "last"\n')


@pytest.mark.parametrize(
    ("until", "cells", "holds"),
    [
        ("site", None, {"catchment"}),
        ("data", None, {"catchment"}),
        ("mesh", 100, {"mesh"}),
        ("model", 100, {"mesh", "ground_altitude", "parameters"}),
    ],
)
def test_a_run_keeps_what_its_steps_made(scratch, until, cells, holds):
    file = _full(scratch)
    with pytest.warns(UserWarning, match="not exported, the run stops before it"):
        said = verbs.run(str(file), until=until)
    assert (said["status"], said["until"], said["cells"]) == ("completed", until, cells)
    assert "nothing was solved" in said["reason"]
    found = verbs.run_of(said["run"])
    names = set(available(found)["name"])
    assert holds - {"catchment"} <= names and "head" not in names
    assert found.problems() == []
    assert ("mesh" in names) == (cells is not None)
    assert verbs.replay(said["run"])["largest_gap"].get("head") is None


def test_the_solved_run_is_never_the_one_that_stopped(scratch):
    file = _full(scratch)
    with pytest.warns(UserWarning):
        stopped = verbs.run(str(file), until="model")
    solved = verbs.run(str(file))
    assert solved["run"] != stopped["run"] and "until" not in solved
    assert "head" in verbs.run_of(solved["run"]).dataset()
    with pytest.warns(UserWarning):
        assert verbs.run(str(file), until="model")["run_id"] == stopped["run_id"]


def test_a_catchment_needs_neither_a_solver_nor_a_model(scratch, monkeypatch):
    monkeypatch.setenv("HMP_BIN", str(scratch / "no_solver_here"))
    done = run(load(_request(scratch, str(DEM))))
    assert done.provenance()["binaries"] == {}
    with pytest.raises(NotFoundError, match="no cell"):
        done.export("head")
    static = run(small(scratch / "m", 'run.until="model"'))
    assert static.export("cell_area", format="geotiff")[0].is_file()


def test_the_files_a_run_read_are_copied(scratch):
    dem = scratch / "dem.tif"
    dem.write_bytes(DEM.read_bytes())
    done = run(load(_request(scratch, "dem.tif", export=[{"variable": "inputs"}])))
    copy = done.path / "exports" / "inputs" / "dem.tif"
    assert copy.read_bytes() == DEM.read_bytes()
    assert "inputs" in set(available(done)["name"])
    with pytest.raises(ConfigError, match="copies whole files: drop file"):
        done.export("inputs", file="a.tif")
    note = dem.with_name("dem.tif.json")
    note.write_text(
        '{"origin": "https://a.org/wcs?apikey=S3CRET&layer=mnt", "p": "ftp://me:pw@b.org"}'
    )
    (copied,) = [p for p in done.export("inputs") if p.suffix == ".json"]
    assert json.loads(copied.read_text()) == {
        "origin": "https://a.org/wcs?apikey=<secret>&layer=mnt",
        "p": "ftp://me:<secret>@b.org",
    }
    dem.write_bytes(b"another one")
    with pytest.raises(StoreError, match="E800.*changed since"):
        done.export("inputs")


def test_a_campaign_cuts_every_catchment_of_a_table(scratch):
    (scratch / "sites.csv").write_text(f"site,x,y\na,{OUTLET[0]},{OUTLET[1]}\n")
    request = json.loads(_request(scratch, str(DEM)).read_text())
    request["site"]["crs"] = "EPSG:2154"
    request["sites"] = {"table": "sites.csv"}
    (scratch / "request.json").write_text(json.dumps(request))
    (row,) = verbs.campaign(str(scratch / "request.json")).to_dict("records")
    assert (row["status"], row["error"]) == ("completed", None)
    assert row["catchment_area"] == pytest.approx(64.7e6, abs=0.1e6)
    assert (scratch / "campaigns" / "nancon.gpkg").is_file()


def test_a_long_run_that_stops_is_not_cut_in_windows(scratch):
    done = run(small(scratch, 'run.chunk="4 months"', 'run.until="data"'))
    assert done.name == "small" and done.chain() == [done]


def test_a_stopped_run_does_not_hide_the_solved_one(scratch):
    solved = run(small(scratch))
    stopped = run(small(scratch, 'run.until="model"'))
    assert stopped.name == "small_v2"
    assert verbs.run_of("small", scratch).name == solved.name
    assert run(small(scratch, 'model.initial.run="small"', 'run.name="next"')).status == "completed"


def test_the_report_of_a_run_that_stopped_shows_its_catchment(scratch, recwarn):
    done = run(small(scratch, 'run.until="model"', "figures.report=true"))
    page = (done.path / "figures" / "report.html").read_text()
    assert "saved no period" in page and "KeyError" not in page
    assert not [w for w in recwarn if "report is not drawn" in str(w.message)]


def test_a_calibration_solves_every_trial(scratch):
    keys = ['run.until="model"', 'calibration.parameters.K.bounds=["1e-6 m/s", "1e-3 m/s"]']
    target = 'calibration.targets.q={observed="data.discharge", metric="nse"}'
    phase = 'calibration.phases=[{name="a", parameters=["K"], targets=["q"], method="bisection"}]'
    with pytest.raises(ConfigError, match="E101.*a calibration solves every trial"):
        calibrate(small(scratch, *keys, target, phase))
    assert not (scratch / "sessions").exists()


def test_a_run_starts_from_no_run_that_stopped(scratch):
    run(small(scratch, 'run.until="model"', 'run.name="first"'))
    with pytest.raises((ConfigError, NotFoundError)):
        run(small(scratch, 'model.initial.run="first"'))


def test_a_step_that_does_not_exist_is_refused(scratch, capsys):
    assert main(["run", str(small_file(scratch)), "--until", "head", "-o", "json"]) == 14
    said = json.loads(capsys.readouterr().out)
    assert said["exit_code"] == 14 and "run.until" in said["error"]


# -- the file in JSON ---------------------------------------------------------------------------


def _json_of(text: str) -> dict:
    return json.loads(json.dumps(tomllib.loads(text), default=str))


def test_a_bad_command_line_is_told_in_json_too(scratch, capsys):
    assert main(["run", "project.json", "-o", "json", "--bogus"]) == 2
    said = json.loads(capsys.readouterr().out)
    assert said["exit_code"] == 2 and "--bogus" in said["error"]


def test_the_doctor_reads_a_json_project(scratch):
    (scratch / "project.json").write_text('{"run": {"nom": "a"}}')
    (row,) = [r for r in checks(scratch) if r["check"] == "project"]
    assert row["state"] == "ko" and "run.nom" in row["detail"]


def test_a_json_file_is_a_project_an_overlay_and_a_base(scratch):
    (scratch / "forms").mkdir()
    tables = _json_of(TEXT)
    (scratch / "project.json").write_text(json.dumps(tables))
    toml = small_file(scratch / "toml")
    same = load(scratch / "project.json").model_dump(exclude={"root"})
    assert same == load(toml).model_dump(exclude={"root"})
    assert verbs.project_file(scratch) == scratch / "project.json"

    form = {
        "unset": "model.Sy",
        "model": {"K": "2e-5 m/s", "drain": None},
        "data": {"dem": "d.tif"},
    }
    (scratch / "forms" / "form.json").write_text(json.dumps(form))
    laid = load(scratch / "project.json", (scratch / "forms" / "form.json",))
    assert laid.model.K.value == "2e-5 m/s" and laid.model.Sy is None
    assert laid.model.drain is not None, "an empty field of a form is a key that is not written"
    assert "forms/d.tif" in str(laid.data.dem.sources[0].path)

    (scratch / "small.toml").write_text('base = "project.json"\n[run]\nname = "b"\n')
    assert load(scratch / "small.toml").run.name == "b"


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ('{"run": {"name": "a",}}', "is not valid JSON"),
        ("[1, 2]", "a project is one object"),
        ('{"model": {"K": NaN}}', "NaN is no JSON number"),
        ('{"run": {}, "run": {}}', "'run' is written twice"),
        ("[" * 100_000, "is not valid JSON"),
        ('{"schema": "hydromodpy.request.v1", "config": {}}', "the top of the file"),
        ('{"run": {"nom": "a"}}', "run.nom: no such key.*request.json"),
    ],
    ids=["comma", "list", "nan", "twice", "deep", "request_v1", "key"],
)
def test_a_json_file_that_does_not_read_is_refused(scratch, text, said):
    file = scratch / "request.json"
    file.write_text(text)
    with pytest.raises(ConfigError, match=f"HMPY.E101.*{said}"):
        load(file)
