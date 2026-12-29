"""The data cache answers a second request without the network, and a frozen run replays it.

The chains play a source function wrapped by `@source` against a data root that holds a
cached SIM2 file of the v2 examples (with its sidecar). The Call allows no host, so any
call of the source function would be refused before it runs. Nothing opens the network.
"""

from __future__ import annotations

import dataclasses
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from hydromodpy.call import Call, OutOfBounds
from hydromodpy.config.load import load
from hydromodpy.data import cache, lock
from hydromodpy.data.source import FileOptions, Loaded, Record, Request, source
from hydromodpy.errors import ConfigError, DataError
from hydromodpy.io import sha256_file
from hydromodpy.pipeline.prepare import prepare
from tests.small_project import TEXT, small, small_file, write_record

BOX = (321284.0, 6800837.0, 336209.0, 6809762.0)
START, END = datetime(2015, 1, 1), datetime(2020, 12, 31)
DAYS = 10  # the grid built below holds ten daily samples on a 2x2 box


class Spec(FileOptions):
    product: str | None = None


@pytest.fixture
def data_root(scratch: Path) -> Path:
    """A data root holding one cached SIM2 grid, built here: ten days of pet on a 2x2 box."""
    import xarray as xr

    root = scratch / "data"
    folder = root / "pet"
    folder.mkdir(parents=True)
    time = np.arange("2015-01-01", "2015-01-11", dtype="datetime64[D]").astype("datetime64[ns]")
    ds = xr.Dataset({"pet": (("time", "y", "x"), np.ones((DAYS, 2, 2)))}, coords={"time": time})
    ds["pet"].attrs["units"] = "mm/day"
    ds.attrs["crs"] = "EPSG:2154"
    ds.attrs["frequency"] = "D"
    path = folder / "pet_sim2_cached.nc"
    ds.to_netcdf(path)
    cache.record(
        root,
        path,
        variable="pet",
        source="sim2",
        bbox=BOX,
        crs="EPSG:2154",
        date_start=datetime(2015, 1, 1),
        date_end=datetime(2020, 12, 31),
        frequency="D",
        unit="mm/day",
        license="etalab-2.0",
    )
    return root


def pet_source(counter: list):
    @source("pet", "sim2", kind="fields", selectors=("extent",), hosts=("api.geosas.fr",))
    def sim2(spec, request, call):
        counter.append(request.bbox)
        raise AssertionError("the network must not be reached")

    return sim2


def request_for(root: Path, bbox=BOX, start=START, end=END) -> Request:
    return Request("pet", root / "pet", bbox=bbox, crs="EPSG:2154", start=start, end=end)


@pytest.mark.parametrize(
    ("bbox", "start", "end"),
    [
        (BOX, START, END),
        ((322000.0, 6801000.0, 330000.0, 6809000.0), START, END),
        (BOX, datetime(2016, 3, 1), datetime(2019, 1, 31)),
    ],
    ids=["same request", "box inside", "period inside"],
)
def test_a_covered_request_never_reaches_the_source(data_root, bbox, start, end):
    counter: list = []
    loaded = pet_source(counter)(
        None,
        request_for(data_root, bbox, start, end),
        Call.bounded(data_root.parent, hosts=(), data_root=data_root),
    )
    assert counter == []
    assert len(loaded.fields) == 1
    assert loaded.fields[0]["pet"].shape == (DAYS, 2, 2)  # the shape of the cached file
    assert float(loaded.fields[0]["pet"].sum()) == float(DAYS * 4)
    (one,) = loaded.provenance  # the cache hit is stamped too: one entry, hashed at read time
    assert one.source == "pet_sim2" and one.path == data_root / "pet" / "pet_sim2_cached.nc"
    assert one.sha256 == sha256_file(one.path)


def test_a_box_outside_the_cache_asks_the_source_and_its_host_is_refused(data_root):
    counter: list = []
    outside = (0.0, 0.0, 10.0, 10.0)

    @source("pet", "sim2", kind="fields", selectors=("extent",), hosts=("api.geosas.fr",))
    def sim2(spec, request, call):
        counter.append(1)
        return Loaded("pet")

    call = Call.bounded(data_root.parent, hosts=(), data_root=data_root)
    with pytest.raises(ConfigError, match="api.geosas.fr") as raised:
        sim2(None, request_for(data_root, outside), call)
    assert raised.value.code == "E107"
    assert counter == []


def test_a_new_grid_is_written_with_its_sidecar_and_answers_the_next_request(scratch):
    import xarray as xr

    root = scratch / "data"
    call = Call.bounded(scratch, hosts=("api.geosas.fr",), data_root=root)
    calls: list = []

    @source("pet", "sim2", kind="fields", selectors=("extent",), hosts=("api.geosas.fr",))
    def sim2(spec, request, call):
        calls.append(request.bbox)
        time = np.arange("2015-01-01", "2015-01-11", dtype="datetime64[D]").astype("datetime64[ns]")
        data = xr.Dataset({"pet": (("time", "y", "x"), np.ones((10, 2, 2)))}, coords={"time": time})
        data["pet"].attrs["units"] = "mm/day"
        data.attrs["frequency"] = "D"
        return Loaded("pet", fields=(data,))

    small = request_for(root, (0.0, 0.0, 1.0, 1.0), datetime(2015, 1, 1), datetime(2015, 1, 10))
    sim2(None, small, call)
    assert calls == [(0.0, 0.0, 1.0, 1.0)]
    index = cache.scan(root)
    (row,) = index.rows
    assert (row.variable, row.source, row.crs, row.unit, row.frequency) == (
        "pet",
        "sim2",
        "EPSG:2154",
        "mm/day",
        "D",
    )
    assert row.path.name == f"pet_sim2_{cache.bbox_hash((0.0, 0.0, 1.0, 1.0))}_20150101_20150110.nc"
    assert row.sha256 == cache.read_sidecar(row.path).sha256

    again = sim2(None, small, Call.bounded(scratch, hosts=(), data_root=root))
    assert calls == [(0.0, 0.0, 1.0, 1.0)]
    assert float(again.fields[0]["pet"].sum()) == 40.0

    # a larger grid replaces the smaller one it contains
    big = request_for(root, (0.0, 0.0, 5.0, 5.0), datetime(2015, 1, 1), datetime(2015, 1, 10))
    sim2(None, big, call)
    assert [r.bbox for r in cache.scan(root).rows] == [(0.0, 0.0, 5.0, 5.0)]


def station_source(counter: list):
    @source("discharge", "hubeau", kind="points", period="required", hosts=("hubeau.eaufrance.fr",))
    def hubeau(spec, request, call):
        counter.append((tuple(spec.stations), request.start, request.end))
        records = []
        for sid in spec.stations:
            if sid == "NODATA":
                continue
            days = np.arange(
                request.start, request.end + np.timedelta64(1, "D"), dtype="datetime64[D]"
            )
            records.append(
                Record(
                    stamps=days.astype("datetime64[s]"),
                    values=np.full(days.size, 2.0),
                    unit="m3/s",
                    source="hubeau",
                    station_id=sid,
                    x=-1.5,
                    y=48.0,
                    crs="EPSG:4326",
                )
            )
        return Loaded("discharge", records=tuple(records))

    return hubeau


def test_a_station_is_cached_completed_for_its_gap_and_marked_empty(scratch):
    root = scratch / "data"
    online = Call.bounded(scratch, hosts=("hubeau.eaufrance.fr",), data_root=root)
    offline_call = Call.bounded(scratch, hosts=(), data_root=root)
    calls: list = []
    hubeau = station_source(calls)
    spec = Spec(stations=["J0014010", "NODATA"])
    first = Request(
        "discharge", root / "discharge", start=datetime(2020, 1, 1), end=datetime(2020, 1, 10)
    )
    got = hubeau(spec, first, online)
    assert [r.station_id for r in got.records] == ["J0014010"]
    assert len(calls) == 1 and calls[0][0] == ("J0014010", "NODATA")
    rows = {r.station_id: r for r in cache.scan(root).rows}
    assert rows["NODATA"].empty and not rows["J0014010"].empty
    assert rows["J0014010"].path.name == "discharge_hubeau_J0014010_20200101_20200110_D.csv"
    assert (root / "discharge" / "discharge_hubeau_LOC.csv").is_file()

    # the same window, with no host allowed: the file and the empty marker answer
    again = hubeau(spec, first, offline_call)
    assert len(calls) == 1
    assert [r.station_id for r in again.records] == ["J0014010"]
    assert again.records[0].x == -1.5 and again.records[0].values.sum() == 20.0

    # a longer window asks only for the two missing parts and merges them
    longer = Request(
        "discharge", root / "discharge", start=datetime(2019, 12, 30), end=datetime(2020, 1, 12)
    )
    with pytest.raises(ConfigError, match="hubeau.eaufrance.fr"):
        hubeau(spec, longer, offline_call)
    grown = hubeau(Spec(stations=["J0014010"]), longer, online)
    assert [(c[1], c[2]) for c in calls[1:]] == [
        (datetime(2019, 12, 30), datetime(2019, 12, 31)),
        (datetime(2020, 1, 11), datetime(2020, 1, 12)),
    ]
    assert grown.records[0].stamps.size == 14
    (row,) = [r for r in cache.scan(root).rows if r.station_id == "J0014010"]
    assert row.path.name == "discharge_hubeau_J0014010_20191230_20200112_D.csv"
    assert len(list((root / "discharge").glob("discharge_hubeau_J0014010_*.csv"))) == 1


def test_a_frozen_run_replays_the_cache_and_refuses_the_rest(data_root, scratch):
    root = data_root
    project = root.parent
    pin = lock.lock_project(lock.lockfile_path(project), root, project_root=project)
    assert lock.verify(root, pin) == []
    text = pin.read_text(encoding="utf-8")
    assert 'schema = "hydromodpy.lock.v2"' in text and "etalab-2.0" in text

    counter: list = []
    frozen = Call(**{**Call.bounded(project, hosts=(), data_root=root).__dict__, "lock": pin})
    got = pet_source(counter)(None, request_for(root), frozen)
    assert len(got.fields) == 1 and counter == []

    with pytest.raises(DataError, match="forbids cache misses") as raised:
        pet_source(counter)(None, request_for(root, (0.0, 0.0, 10.0, 10.0)), frozen)
    assert raised.value.code == "E210"

    nc = root / "pet" / "pet_sim2_cached.nc"
    nc.write_bytes(nc.read_bytes() + b"x")
    with pytest.raises(DataError, match="SHA-256 mismatch") as raised:
        pet_source(counter)(None, request_for(root), frozen)
    assert raised.value.code == "E210"
    assert [m.kind for m in lock.verify(root, pin, strict=True)] == ["sha256"]


def test_a_url_fills_the_cache_once_then_a_frozen_run_replays_it(scratch):
    """A local server on 127.0.0.1 stands for the remote file. It is stopped before the replay."""
    import functools
    import hashlib
    import http.server
    import threading

    from hydromodpy.data.source import UrlOptions, fetch_url

    serve = scratch / "serve"
    serve.mkdir()
    (serve / "r.csv").write_text("datetime,value\n2020-01-01,1.0\n")
    digest = hashlib.sha256((serve / "r.csv").read_bytes()).hexdigest()

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

    server = http.server.HTTPServer(
        ("127.0.0.1", 0), functools.partial(Quiet, directory=str(serve))
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/r.csv"
    root = scratch / "project" / "data"
    request = Request("recharge", root / "recharge")
    spec = UrlOptions(url=url, sha256=digest, license="CC-BY-4.0")
    try:
        got = fetch_url(
            "recharge",
            spec,
            request,
            Call.bounded(scratch / "project", hosts={"127.0.0.1"}, data_root=root),
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert got.name == f"recharge_url_127-0-0-1_{digest[:8]}.csv"
    (row,) = cache.scan(root).rows
    assert (row.variable, row.source, row.origin, row.license, row.state) == (
        "recharge",
        "url",
        url,
        "CC-BY-4.0",
        "raw",
    )
    assert row.sha256 == digest and row.bytes == got.stat().st_size

    # the server is gone and the call allows no host: the digest finds the file
    offline = Call.bounded(scratch / "project", hosts=(), data_root=root)
    assert fetch_url("recharge", spec, request, offline) == got

    # a frozen replay reads the same cache, and the lockfile pins its digest and licence
    pin = lock.lock_project(lock.lockfile_path(scratch / "project"), root)
    (pinned,) = lock.read_inputs(pin)
    assert (pinned.sha256, pinned.license, pinned.path) == (
        digest,
        "CC-BY-4.0",
        f"recharge/{got.name}",
    )
    frozen = Call(**{**offline.__dict__, "lock": pin})
    assert fetch_url("recharge", spec, request, frozen) == got


def test_the_headers_of_the_server_are_kept_in_the_sidecar(scratch):
    import functools
    import http.server
    import threading

    from hydromodpy.data.source import UrlOptions, fetch_url

    serve = scratch / "serve"
    serve.mkdir()
    (serve / "r.csv").write_text("a,b\n1,2\n")

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

    server = http.server.HTTPServer(
        ("127.0.0.1", 0), functools.partial(Quiet, directory=str(serve))
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    root = scratch / "data"
    call = Call.bounded(scratch, hosts={"127.0.0.1"}, data_root=root)
    request = Request("recharge", root / "recharge")
    try:
        import hashlib

        digest = hashlib.sha256((serve / "r.csv").read_bytes()).hexdigest()
        spec = UrlOptions(url=f"http://127.0.0.1:{server.server_address[1]}/r.csv", sha256=digest)
        first = fetch_url("recharge", spec, request, call)
        (row,) = cache.scan(root).rows
        assert row.last_modified and row.origin == spec.url
        assert fetch_url("recharge", spec, request, call) == first
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_a_frozen_run_reads_one_chronicle_with_its_location_file(scratch):
    """The key names one chronicle, the lockfile pins the file of the stations beside it too."""
    days = pd.date_range("2001-01-01", "2001-12-31")
    write_record(scratch, "discharge", "m3/s", {"Q1": (500.0, 500.0, pd.Series(0.01, days))})
    named = '[{ source = "file", path = "discharge/discharge_file_Q1.csv", unit = "m3/s" }]'
    project = small(scratch, f"data.discharge.sources = {named}")
    pin = lock.lock_project(
        lock.lockfile_path(scratch), None, data=project.data, project_root=scratch
    )
    pinned = {Path(item.path).name for item in lock.read_inputs(pin)}
    assert pinned == {"discharge_file_Q1.csv", "discharge_file_LOC.csv"}
    frozen = dataclasses.replace(Call.local(scratch), lock=pin)
    assert len(prepare(project, frozen, until="data").step.loaded["discharge"].records) == 1


def test_the_file_of_the_dem_is_an_input_of_the_run_with_its_source(scratch):
    """A downloaded DEM is named by no key, so the site carries the file it was read from."""
    import rasterio

    heights = np.add.outer(np.zeros(20), np.linspace(50.0, 20.0, 20)).astype("float32")
    shape = {"driver": "GTiff", "width": 20, "height": 20, "count": 1, "dtype": "float32"}
    place = rasterio.transform.from_origin(0.0, 2000.0, 100.0, 100.0)
    file = scratch / "dem.tif"
    with rasterio.open(file, "w", crs="EPSG:2154", transform=place, nodata=-1.0, **shape) as tif:
        tif.write(heights, 1)
    synthetic = TEXT[TEXT.index("synthetic") : TEXT.index("[model]")]
    text = TEXT.replace(synthetic, 'bbox = [400, 400, 1600, 1600]\nterrain_engine = "numpy_d8"\n\n')
    small_file(scratch, text + '\n[data.dem]\nsources = [{ source = "file", path = "dem.tif" }]\n')
    loaded = prepare(small(scratch), until="data").step.loaded["dem"]
    assert [path.name for path in loaded.files] == ["dem.tif"]
    assert [entry.source for entry in loaded.provenance] == ["dem_file"]


def shared_project(folder: Path, name: str, *sets: str, shared: str = "shared"):
    """A project beside `folder/<shared>`, which holds the gauge record both projects read."""
    days = pd.date_range("2001-01-01", "2001-12-31")
    gauge = {"G1": (500.0, 500.0, pd.Series(np.full(days.size, 0.01), index=days))}
    entry = write_record(folder / shared, "discharge", "m3/s", gauge)
    entry = entry.replace('path = "discharge"', 'path = "data:discharge"')
    return small(folder / name, entry, f'data.folder="../{shared}"', *sets)


def test_two_projects_read_one_data_folder_named_in_their_file(scratch):
    from hydromodpy.pipeline.run import run

    for name in ("first", "second"):
        done = prepare(shared_project(scratch, name))
        assert done.call.data_root == (scratch / "shared").resolve()
        assert done.call.root == (scratch / name).resolve()
        (record,) = done.step.loaded["discharge"].records
        assert record.values.mean() == pytest.approx(0.01)

    # the folder says where the files sit: the same bytes elsewhere are the same run
    first = run(shared_project(scratch, "first"))
    again = run(shared_project(scratch, "first", shared="moved"))
    assert again.path == first.path and again.outcome()["run_id"] == first.outcome()["run_id"]
    assert first.path.parent == (scratch / "first" / "runs").resolve()


def test_the_data_root_of_the_call_wins_and_its_bounds_hold(scratch):
    project = shared_project(scratch, "first")
    root = scratch / "first"
    other = project.call(Call.local(root, data_root=scratch / "other"))
    assert other.data_root == (scratch / "other").resolve()
    assert project.call(Call.local(root)).data_root == (scratch / "shared").resolve()
    with pytest.raises(OutOfBounds, match=r"\[data\] folder: the path .* is outside"):
        project.call(Call.bounded(root))


def test_a_base_file_names_the_data_folder_from_its_own_place(scratch):
    (scratch / "common").mkdir()
    (scratch / "common" / "base.toml").write_text('[data]\nfolder = "../shared"\n')
    text = 'base = "../../common/base.toml"\n' + TEXT
    project = load(small_file(scratch / "projects" / "one", text))
    assert project.call().data_root == (scratch / "shared").resolve()


def test_a_published_copy_keeps_no_way_to_the_shared_folder(scratch):
    from hydromodpy.pipeline.publish import publish
    from hydromodpy.pipeline.replay import replay
    from hydromodpy.pipeline.run import run
    from hydromodpy.runs.run import open as open_run

    done = run(shared_project(scratch, "first"))
    publish([done], scratch / "copy", all_inputs=True)
    folder = load(scratch / "copy" / "runs" / "small" / "config.toml").data.folder
    assert folder == Path("inputs/shared"), "the shared folder came with what was read in it"
    (scratch / "shared").rename(scratch / "gone")
    _, gaps = replay(open_run(scratch / "copy" / "runs" / "small"))
    assert max(gaps.values()) == 0.0
