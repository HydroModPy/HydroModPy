"""The data cache, its sidecars, the unit conversions and the network client.

Expected values come from the v2 (`bbox_hash`, `convert_value`, the golden sidecars of
`tests/regression/data/test_sidecar_golden.py`). The network client is played against a
fake transport under `requests.Session.request`, so no connection is opened.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Bounds, Call
from hydromodpy.data import SOURCES, cache, http, oceanic
from hydromodpy.data.source import INTERNAL_UNIT, Request, Window, convert
from hydromodpy.data.stations import DischargeHubeau
from hydromodpy.errors import ConfigError, DataError

D = datetime

# -- names ---------------------------------------------------------------------------------

BOXES = [
    ((321284.0, 6800837.0, 336209.0, 6809762.0), "2a58bb92"),
    ((-1.5, 48.0, -1.5, 48.0), "9855f280"),
    ((0.0, 43.0, 5.0, 48.0), "6f9f3a55"),
]


@pytest.mark.parametrize(("box", "expected"), BOXES)
def test_bbox_hash_is_the_v2_one(box, expected):
    assert cache.bbox_hash(box) == expected


NAMES = [
    (
        cache.grid_name("pet", "sim2", BOXES[0][0], D(2015, 1, 1), D(2020, 12, 31)),
        "pet_sim2_2a58bb92_20150101_20201231.nc",
    ),
    (cache.grid_name("pet", "sim2", None, None, None), "pet_sim2.nc"),
    (cache.chronicle_stem("water_quality", "hubeau", "J7083-110"), "waterquality_hubeau_J7083_110"),
    (
        cache.chronicle_name("discharge_hubeau_J001401001", D(2015, 1, 1), D(2020, 12, 31), "D"),
        "discharge_hubeau_J001401001_20150101_20201231_D.csv",
    ),
    (cache.loc_name("discharge", "hubeau"), "discharge_hubeau_LOC.csv"),
    (
        cache.empty_path_for(Path("d"), "discharge_hubeau_B").as_posix(),
        "d/discharge_hubeau_B_empty.csv",
    ),
    (cache.sidecar_path_for("a/b.nc").as_posix(), "a/b.nc.json"),
]


@pytest.mark.parametrize(("got", "expected"), NAMES)
def test_file_names(got, expected):
    assert got == expected


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("a.tif.json", "a.tif"),
        ("a.json", None),
        ("a.nc.JSON", "a.nc"),
        ("a.txt.json", None),
        ("a.tif", None),
    ],
)
def test_a_sidecar_is_told_by_its_name(name, data):
    found = cache.data_path_for_sidecar(Path(name))
    assert (None if found is None else found.name) == data


# -- units, from convert_value of the v2 --------------------------------------------------------

CONVERSIONS = [
    (300.0, "K", "degC", 26.850000000000023),
    (32.0, "degF", "degC", 0.0),
    (15.0, "degC", "K", 288.15),
    (0.35, "fraction", "%", 35.0),
    (45.0, "%", "fraction", 0.45),
    (2500.0, "ug/L", "mg/L", 2.5),
    (3.0, "g/L", "mg/L", 3000.0),
    (1.2e-05, "kg m-2 s-1", "mm/day", 1.0368),
    (1.2e-05, "kg/m2/s", "mm/day", 1.0368),
    (0.004, "kg/kg", "fraction", 0.004),
    (250.0, "L/s", "m3/s", 0.25),
    (12.0, "mm/day", "mm/s", 0.0001388888888888889),
    (7.0, "mm/day", "m/s", 8.101851851851852e-08),
    (1000.0, "J/cm2/day", "MJ/m2/d", 10.0),
    (5.0, "km", "m", 5000.0),
    (86.4, "W/m2", "MJ/m2/d", 7.4649600000000005),
]


@pytest.mark.parametrize(("value", "src", "dst", "expected"), CONVERSIONS)
def test_conversions_equal_the_v2(value, src, dst, expected):
    assert convert(value, src, dst) == expected
    assert np.array_equal(convert(np.array([value, value]), src, dst), [expected, expected])


def test_the_same_unit_returns_the_data_itself():
    data = np.arange(3.0)
    assert convert(data, "mm/day", "mm/day") is data


@pytest.mark.parametrize(
    ("src", "dst", "said"),
    [
        ("m", "degC", "Incompatible units"),
        ("furlong", "m", "Unknown unit: 'furlong'"),
        ("mg/L", "%", "Incompatible"),
    ],
)
def test_incompatible_units_are_refused(src, dst, said):
    with pytest.raises(ValueError, match=said):
        convert(1.0, src, dst)


def test_the_internal_units_convert_to_themselves():
    assert INTERNAL_UNIT["pet"] == "mm/day" and INTERNAL_UNIT["discharge"] == "m3/s"
    for unit in INTERNAL_UNIT.values():
        assert convert(1.0, unit, unit) == 1.0


@pytest.mark.parametrize(
    ("fields", "said"),
    [
        ({"start": "2020-01-01", "end": "2020-01-01"}, "start < end"),
        ({"start": "2020-02-01", "end": "2020-01-01"}, "start < end"),
    ],
)
def test_a_window_needs_both_dates_in_order(fields, said):
    with pytest.raises(ValueError, match=said):
        Window(**fields)
    assert Window(start="2020-01-01", end="2020-02-01").end == date(2020, 2, 1)
    assert Window(start="2020-01-01").end is None  # the other bound is the one of the run


# -- the sidecar ------------------------------------------------------------------------------------


def test_a_written_sidecar_reads_back_equal(scratch):
    root = scratch / "data"
    station = root / "discharge" / "discharge_hubeau_ST_A_20200101_20201231_D.csv"
    station.parent.mkdir(parents=True)
    station.write_text("payload")
    row = cache.record(
        root,
        station,
        variable="discharge",
        source="hubeau",
        station_id="ST_A",
        product="QmnJ",
        bbox=(-1.5, 48.0, -1.5, 48.0),
        crs="EPSG:4326",
        date_start=D(2020, 1, 1),
        date_end=D(2020, 12, 31),
        frequency="D",
        unit="m3/s",
        source_unit="L/s",
        license="etalab-2.0",
    )
    assert cache.read_sidecar(station) == cache.Sidecar(
        source="hubeau",
        variable="discharge",
        station_id="ST_A",
        product="QmnJ",
        bbox=(-1.5, 48.0, -1.5, 48.0),
        crs="EPSG:4326",
        date_start="2020-01-01T00:00:00",
        date_end="2020-12-31T00:00:00",
        frequency="D",
        unit="m3/s",
        source_unit="L/s",
        license="etalab-2.0",
        sha256=row.sha256,
        bytes=7,
    )
    (found,) = cache.scan(root).select("discharge", "hubeau")
    assert found.sha256 == row.sha256 and found.path == row.path


def test_a_sidecar_round_trips_and_a_timestamp_is_utc(scratch):
    path = scratch / "a.csv"
    path.write_text("x")
    side = cache.Sidecar(
        source="hubeau",
        variable="v",
        sha256="0" * 64,
        bytes=1,
        fetched_at=D(2026, 1, 2, 3, tzinfo=UTC),
    )
    cache.write_sidecar(path, side)
    assert (
        json.loads(cache.sidecar_path_for(path).read_text())["fetched_at"] == "2026-01-02T03:00:00Z"
    )
    assert cache.read_sidecar(path) == side


def test_a_rewrite_keeps_what_the_same_bytes_already_said(scratch):
    root = scratch
    path = root / "v" / "a.csv"
    path.parent.mkdir()
    path.write_text("x")
    first = cache.record(
        root,
        path,
        variable="v",
        source="s",
        unit="mm/day",
        license="CC-BY-4.0",
        fetched_at=D(2026, 1, 1, tzinfo=UTC),
    )
    again = cache.record(root, path, variable="v", source="s", fetched_at=D(2027, 1, 1, tzinfo=UTC))
    assert (again.unit, again.license, again.fetched_at) == (
        "mm/day",
        "CC-BY-4.0",
        first.fetched_at,
    )


# -- covers and find ----------------------------------------------------------------------------------


def row(**kw) -> cache.Row:
    base = {"path": Path("x.nc"), "variable": "v", "source": "s"}
    return cache.Row(**{**base, **kw})


COVERS = [
    (row(date_start="2015-01-01", date_end="2020-12-31"), D(2016, 1, 1), D(2019, 1, 1), True),
    (row(date_start="2015-01-01", date_end="2020-12-31"), D(2014, 12, 31), None, False),
    (row(date_start="2015-01-01", date_end="2020-12-31"), None, D(2021, 1, 1), False),
    (row(date_start="2015-01-01", date_end="2020-12-31"), None, None, True),
    (row(date_start=None, date_end="2020-12-31"), D(2016, 1, 1), None, False),
    (row(date_start="2015-01-01T00:00:00Z", date_end="2020-12-31"), D(2015, 1, 1), None, True),
    (
        row(empty=True, asked_window=("2015-01-01", "2020-12-31")),
        D(2016, 1, 1),
        D(2017, 1, 1),
        True,
    ),
    (
        row(empty=True, asked_window=("2015-01-01", "2020-12-31")),
        D(2014, 1, 1),
        D(2017, 1, 1),
        False,
    ),
    (row(empty=True), None, None, True),
    (row(empty=True), D(2016, 1, 1), None, False),
]


@pytest.mark.parametrize(("r", "start", "end", "expected"), COVERS)
def test_covers(r, start, end, expected):
    assert cache.covers(r, start, end) is expected


CONTAINS = [
    ((0, 0, 10, 10), (1, 1, 9, 9), True),
    ((0, 0, 10, 10), (0, 0, 10, 10), True),
    ((0, 0, 10, 10), (-1, 1, 9, 9), False),
    ((0, 0, 10, 10), (1, 1, 9, 11), False),
    (None, (1, 1, 2, 2), False),
]


@pytest.mark.parametrize(("outer", "inner", "expected"), CONTAINS)
def test_contains(outer, inner, expected):
    assert cache.contains(outer, inner) is expected


@pytest.fixture
def filled(scratch):
    """A data root with two grids of one variable, a chronicle and an empty station."""
    root = scratch / "data"
    folder = root / "pet"
    folder.mkdir(parents=True)
    kept = {}
    for name, box, fetched in (
        ("old", (0.0, 0.0, 10.0, 10.0), D(2026, 1, 1, tzinfo=UTC)),
        ("new", (0.0, 0.0, 10.0, 10.0), D(2026, 6, 1, tzinfo=UTC)),
        ("small", (2.0, 2.0, 4.0, 4.0), D(2026, 7, 1, tzinfo=UTC)),
    ):
        path = folder / f"{name}.nc"
        path.write_text(name)
        kept[name] = cache.record(
            root,
            path,
            variable="pet",
            source="sim2",
            bbox=box,
            date_start=D(2015, 1, 1),
            date_end=D(2020, 12, 31),
            fetched_at=fetched,
        )
    return root, kept


FINDS = [
    (dict(bbox=(1, 1, 9, 9)), "new"),  # newest fetched among the boxes that contain it
    (dict(bbox=(2.5, 2.5, 3, 3)), "small"),
    (dict(bbox=(1, 1, 9, 9), start=D(2014, 1, 1)), None),
    (dict(bbox=(1, 1, 9, 9), start=D(2016, 1, 1), end=D(2018, 1, 1)), "new"),
    (dict(bbox=(5, 5, 1, 1)), None),  # an inverted box
    (dict(bbox=(-5, -5, 1, 1)), None),
    (dict(product="QmnJ"), None),
    (dict(), "small"),
]


@pytest.mark.parametrize(("ask", "expected"), FINDS)
def test_find_returns_the_newest_row_that_holds_the_request(filled, ask, expected):
    root, kept = filled
    found = cache.find(cache.scan(root), "pet", "sim2", **ask)
    assert (None if found is None else found.path.stem) == expected


def test_find_by_station_sees_an_empty_row_and_a_box_search_does_not(filled):
    root, _ = filled
    stem = cache.chronicle_stem("pet", "sim2", "B")
    cache.record_empty(
        root,
        cache.empty_path_for(root / "pet", stem),
        variable="pet",
        source="sim2",
        station_id="B",
        asked_window=(D(2015, 1, 1), D(2020, 12, 31)),
    )
    index = cache.scan(root)
    assert cache.find(index, "pet", "sim2", station_id="B").empty
    assert cache.find(index, "pet", "sim2", station_id="B", start=D(2010, 1, 1)) is None
    assert not cache.find(index, "pet", "sim2", bbox=(1, 1, 2, 2)).empty


def test_a_station_keeps_one_live_row(scratch):
    root = scratch
    folder = root / "h"
    first = folder / "h_s_A_20200101_20200110_D.csv"
    second = folder / "h_s_A_20200101_20200120_D.csv"
    folder.mkdir()
    first.write_text("1")
    second.write_text("2")
    cache.record(root, first, variable="h", source="s", station_id="A")
    cache.record(root, second, variable="h", source="s", station_id="A")
    assert [r.path.name for r in cache.scan(root).rows] == [second.name]
    assert not first.exists() and not cache.sidecar_path_for(first).exists()
    cache.record_empty(
        root, cache.empty_path_for(folder, "h_s_A"), variable="h", source="s", station_id="A"
    )
    (only,) = cache.scan(root).rows
    assert only.empty and not second.exists()


def test_an_orphan_sidecar_and_a_foreign_json_are_no_rows(filled):
    root, kept = filled
    kept["old"].path.unlink()
    (root / "pet" / "manifest.json").write_text("{}")
    (root / "blobs").mkdir()
    (root / "blobs" / "b.nc.json").write_text('{"source": "x", "variable": "v"}')
    index = cache.scan(root)
    assert {r.path.stem for r in index.rows} == {"new", "small"}
    assert [p.name for p in index.orphans] == ["old.nc.json"]


def test_a_changed_file_is_stale_only_when_its_bytes_change(filled):
    root, kept = filled
    row_ = kept["new"]
    assert not cache.is_stale(row_)
    future = row_.sidecar_path.stat().st_mtime + 10
    os.utime(row_.path, (future, future))  # a copy by cp: newer, same bytes
    assert not cache.is_stale(row_)
    row_.path.write_text("other bytes")
    assert cache.is_stale(row_)
    row_.path.unlink()
    assert cache.is_stale(row_)


def test_subsume_removes_the_grids_a_new_one_contains(filled):
    root, kept = filled
    folder = root / "pet"
    big = folder / "big.nc"
    big.write_text("big")
    keep = cache.record(
        root,
        big,
        variable="pet",
        source="sim2",
        bbox=(0.0, 0.0, 20.0, 20.0),
        date_start=D(2015, 1, 1),
        date_end=D(2020, 12, 31),
    )
    cited = frozenset({kept["new"].sha256})
    assert cache.subsume(root, keep, since_ns=0, cited=lambda: cited) == 0  # all written after 0
    assert cache.subsume(root, keep, cited=lambda: cited) == 2
    assert {r.path.stem for r in cache.scan(root).rows} == {"big", "new"}
    assert cache.subsume(root, keep) == 1  # nothing cited, "new" goes


def test_prune_keeps_the_cited_rows_and_leaves_the_rest(scratch):
    root = scratch / "data"
    folder = root / "pet"
    folder.mkdir(parents=True)
    cited = folder / "cited.nc"
    gone = folder / "gone.nc"
    for path in (cited, gone):
        path.write_text(path.name)
    keep = cache.record(
        root, cited, variable="pet", source="sim2", fetched_at=D(2026, 1, 1, tzinfo=UTC)
    )
    drop = cache.record(
        root, gone, variable="pet", source="sim2", fetched_at=D(2026, 1, 2, tzinfo=UTC)
    )
    (root / "pet" / "orphan.nc.json").write_text('{"source": "sim2", "variable": "pet"}')

    report = cache.prune(root, keep=[keep.sha256], delete_files=True)
    assert report.removed == (gone,) and report.kept_cited == (cited,)
    assert cache.scan(root).rows == (keep,)
    assert not gone.exists() and cited.is_file()
    assert not (root / "pet" / "orphan.nc.json").exists()  # a sidecar whose file is gone leaves

    again = cache.prune(root, keep=[], dry_run=True)
    assert again.removed == (cited,) and again.dry_run and cited.is_file()  # nothing written


def test_a_user_file_is_counted_and_never_a_row(scratch):
    path = scratch / "mine.csv"
    path.write_text("1")
    cache.write_sidecar(path, cache.Sidecar(source="file", variable="v", bytes=1))
    index = cache.scan(scratch)
    assert index.user_files == (path.resolve(),) and index.rows == ()
    with pytest.raises(DataError, match="user file"):
        cache.record(scratch, path, variable="v", source="file")


def test_the_station_lock_is_taken_again_by_the_same_thread(scratch):
    with cache.chronicle(scratch, "s_A") as outer, cache.chronicle(scratch, "s_A") as inner:
        assert outer == inner == []


# -- the network client, over a fake transport ------------------------------------------------------


class Reply:
    def __init__(self, status=200, body=b"", headers=None, payload=None):
        self.status_code, self.headers, self.body, self.payload = (
            status,
            headers or {},
            body,
            payload,
        )

    def json(self):
        if self.payload is None:
            raise ValueError("no json")
        return self.payload

    def iter_content(self, chunk_size=1):
        yield from (self.body[i : i + chunk_size] for i in range(0, len(self.body), chunk_size))

    def close(self):
        pass


@pytest.fixture
def wire(monkeypatch):
    """Replace the transport and the DNS: the client code runs as written."""
    import requests

    sent: list[tuple[str, str, dict]] = []
    queue: list[Reply | Exception] = []

    def request(self, method, url, **kw):
        sent.append((method, url, kw))
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(requests.Session, "request", request)
    monkeypatch.setattr(
        http.socket, "getaddrinfo", lambda host, port: [(2, 1, 6, "", ("93.184.216.34", 0))]
    )
    monkeypatch.setattr(http.time, "sleep", lambda s: sent.append(("sleep", f"{s:.1f}", {})))
    return sent, queue


def call(*hosts, **kw) -> Call:
    return Call(Path("."), Path("."), Bounds(hosts=frozenset(hosts) if hosts else None, **kw))


def test_a_503_is_retried_with_the_delay_the_server_asks(wire):
    sent, queue = wire
    queue += [Reply(503, headers={"Retry-After": "2"}), Reply(200, payload={"ok": 1})]
    assert http.get_json(call(), "https://a.example/x", {"q": 1}) == {"ok": 1}
    assert [s[0] for s in sent] == ["GET", "sleep", "GET"]
    assert sent[1][1] == "2.0"
    assert sent[0][2]["timeout"] == 30.0 and sent[0][2]["allow_redirects"] is False


def test_the_backoff_doubles_up_to_the_retries_then_gives_up(wire):
    import requests

    sent, queue = wire
    queue.append(requests.ConnectionError("down"))
    slow = replace(call(), network=http.NetworkNumbers(retry_wait=1.0))
    with pytest.raises(DataError, match="failed after 5 attempts") as raised:
        http.get(slow, "https://a.example/x")
    assert raised.value.code == "E205"
    delays = [float(s[1]) for s in sent if s[0] == "sleep"]
    assert len(delays) == 4
    for delay, base in zip(delays, (1, 2, 4, 8), strict=True):
        assert base <= delay <= base * 1.25 + 0.05  # the jitter adds up to a quarter


def test_get_json_returns_none_on_404_only(wire):
    sent, queue = wire
    queue.append(Reply(404))
    assert http.get_json(call(), "https://a.example/x") is None
    queue[:] = [Reply(400)]
    with pytest.raises(DataError, match="status 400") as raised:
        http.get_json(call(), "https://a.example/x")
    assert raised.value.code == "E204"
    queue[:] = [Reply(200)]
    with pytest.raises(DataError, match="not valid JSON"):
        http.get_json(call(), "https://a.example/x")


def test_pages_collect_every_page(wire):
    sent, queue = wire
    queue += [
        Reply(payload={"count": 5, "data": [{"i": 0}, {"i": 1}]}),
        Reply(payload={"count": 5, "data": [{"i": 2}, {"i": 3}]}),
        Reply(payload={"count": 5, "data": [{"i": 4}]}),
    ]
    records = http.pages(call(), "https://a.example/x", {"k": "v"}, size=2)
    assert [r["i"] for r in records] == [0, 1, 2, 3, 4]
    assert [s[2]["params"]["page"] for s in sent] == [1, 2, 3]
    assert sent[0][2]["params"]["size"] == 2


def test_each_hop_of_a_redirect_is_checked_against_the_hosts(wire):
    sent, queue = wire
    queue += [Reply(302, headers={"Location": "https://evil.example/y"})]
    with pytest.raises(ConfigError, match="evil.example") as raised:
        http.get(call("a.example"), "https://a.example/x")
    assert raised.value.code == "E107"
    assert [s[1] for s in sent] == ["https://a.example/x"]


def test_a_redirect_loop_stops_at_five_hops(wire):
    sent, queue = wire
    queue += [Reply(302, headers={"Location": "https://a.example/y"})]
    with pytest.raises(DataError, match="exceeded 5 redirects"):
        http.get(call(), "https://a.example/x")
    assert len(sent) == 6


def test_a_private_address_is_refused_unless_the_host_is_named(wire, monkeypatch):
    monkeypatch.setattr(
        http.socket, "getaddrinfo", lambda host, port: [(2, 1, 6, "", ("10.0.0.5", 0))]
    )
    with pytest.raises(ConfigError, match="non-public address"):
        http.guard_url(call(), "https://intranet.example/x")
    http.guard_url(call("intranet.example"), "https://intranet.example/x")


def test_a_download_follows_a_server_to_a_signed_address(wire, scratch):
    """GitHub sends the reader of a release file to a store whose address carries a signature."""
    sent, queue = wire
    signed = "https://store.example/f?sig=abc&se=2027"
    queue += [Reply(302, headers={"Location": signed}), Reply(200), Reply(200, b"zip")]
    http.download(call(), "https://a.example/f", scratch / "f.zip")
    assert (scratch / "f.zip").read_bytes() == b"zip"
    assert [s[:2] for s in sent] == [
        ("HEAD", "https://a.example/f"),
        ("HEAD", signed),
        ("GET", signed),
    ]
    with pytest.raises(ConfigError, match="signature parameter 'sig'"):
        http.download(call(), signed, scratch / "g.zip")


def test_a_download_is_hashed_ceilinged_and_atomic(wire, scratch):
    import hashlib

    sent, queue = wire
    body = b"x" * 1000
    digest = hashlib.sha256(body).hexdigest()
    head = Reply(200, headers={"ETag": '"e1"', "Content-Length": "1000"})
    get = Reply(
        200,
        body,
        headers={
            "Content-Type": "image/tiff",
            "Content-Disposition": 'attachment; filename="a/b.tif"',
        },
    )
    queue += [head, get]
    got = http.download(call(), "https://a.example/f", scratch / "d" / "f.bin", digest)
    assert (got.sha256, got.size, got.etag, got.filename, got.content_type) == (
        digest,
        1000,
        '"e1"',
        "b.tif",
        "image/tiff",
    )
    assert (scratch / "d" / "f.bin").read_bytes() == body
    assert not list((scratch / "d").glob(".*part"))

    queue[:] = [head, get]
    with pytest.raises(DataError, match="hashes to") as raised:
        http.download(call(), "https://a.example/f", scratch / "d" / "g.bin", "0" * 64)
    assert raised.value.code == "E203" and not (scratch / "d" / "g.bin").exists()

    queue[:] = [head, get]
    small = call(max_download_bytes=500)
    with pytest.raises(ConfigError, match="byte ceiling") as raised:
        http.download(small, "https://a.example/f", scratch / "d" / "h.bin")
    assert raised.value.code == "E107" and not list((scratch / "d").glob("h.bin*"))


# -- [data.network]: the limits of the call hold ------------------------------------------------------


@pytest.mark.parametrize(
    ("limit", "asked", "waited"),
    [
        (None, {}, 30.0),  # the default table, a call with no limit
        (None, {"answer_time_limit": 900}, 900.0),
        (10.0, {"answer_time_limit": 900}, 10.0),  # a project never raises the limit of the call
        (10.0, {"answer_time_limit": 2}, 2.0),  # and may lower it
    ],
)
def test_one_request_waits_the_smaller_of_the_two_limits(wire, limit, asked, waited):
    sent, queue = wire
    queue.append(Reply(200, payload={}))
    bounded = replace(call(timeout_s=limit), network=http.NetworkNumbers(**asked))
    http.get_json(bounded, "https://a.example/x")
    assert sent[0][2]["timeout"] == waited


def test_a_server_call_caps_a_long_wait_a_project_asks(wire, scratch):
    sent, queue = wire
    queue.append(Reply(200, payload={}))
    server = Call.bounded(scratch, hosts=("a.example",))
    network = http.NetworkNumbers(answer_time_limit=3600)
    http.get_json(replace(server, network=network), "https://a.example/x")
    assert sent[0][2]["timeout"] == 300.0


@pytest.mark.parametrize(("of_call", "asked"), [(500, 10 * 2**30), (2**31, 500)])
def test_a_download_stops_at_the_smaller_of_the_two_ceilings(wire, scratch, of_call, asked):
    _, queue = wire
    queue += [Reply(200), Reply(200, body=b"x" * 1000)]
    bounded = call(max_download_bytes=of_call)
    bounded = replace(bounded, network=http.NetworkNumbers(largest_download=asked))
    with pytest.raises(ConfigError, match=r"byte ceiling \(500 bytes\)"):
        http.download(bounded, "https://a.example/f", scratch / "f.bin")


def test_an_address_never_widens_the_hosts_of_the_call(wire, scratch):
    network = http.NetworkNumbers(addresses={"hubeau": "https://mirror.example/api"})
    bounds = Bounds(hosts=frozenset({"hubeau.eaufrance.fr"}))
    bounded = Call(scratch, scratch, bounds, network=network)
    spec = DischargeHubeau(source="hubeau", stations=["J001401001"])
    request = Request(
        variable="discharge", folder=scratch, start=datetime(2001, 1, 1), end=datetime(2001, 2, 1)
    )
    with pytest.raises(ConfigError, match="the host 'mirror.example'") as raised:
        SOURCES["discharge_hubeau"](spec, request, bounded)
    assert raised.value.code == "E107" and wire[0] == []


def test_a_service_that_moved_is_repaired_by_its_address(wire):
    sent, queue = wire
    queue.append(Reply(200, payload={}))
    network = http.NetworkNumbers(addresses={"shom_tides": "https://mirror.example/tides"})
    oceanic._get(replace(call("mirror.example"), network=network), "service/tidegauges")
    assert sent[0][1] == "https://mirror.example/tides/service/tidegauges"


@pytest.mark.parametrize(
    "url", ["http://a.example/api", "ftp://a.example/api", "https://me:pw@a.example/api", "a/b"]
)
def test_a_service_address_that_cannot_be_asked_is_refused(url):
    with pytest.raises(ValueError, match="overpass"):
        http.ServiceAddresses(overpass=url)


def test_the_session_ignores_the_environment():
    session = http._session()
    assert session.trust_env is False
    session.close()


def test_an_unpinned_url_is_revalidated_by_its_etag_and_downloaded_again_when_it_changes(
    wire, scratch
):
    from hydromodpy.data.source import UrlOptions, fetch_url

    sent, queue = wire
    root = scratch / "data"
    request = Request("pet", root / "pet")
    here = Call.bounded(scratch, hosts={"a.example"}, data_root=root)
    spec = UrlOptions(url="https://a.example/dem.tif", license="CC-BY-4.0")
    queue += [
        Reply(200, headers={"ETag": '"v1"'}),
        Reply(200, b"v1 bytes", headers={"ETag": '"v1"'}),
    ]
    first = fetch_url("pet", spec, request, here)
    assert first.name.startswith("pet_url_a-example_") and first.suffix == ".tif"
    (row,) = cache.scan(root).rows
    assert (row.origin, row.etag, row.license) == (spec.url, '"v1"', "CC-BY-4.0")

    sent.clear()
    queue[:] = [Reply(200, headers={"ETag": '"v1"'})]
    assert fetch_url("pet", spec, request, here) == first
    assert [s[0] for s in sent] == ["HEAD"]  # revalidated, not downloaded

    sent.clear()
    queue[:] = [
        Reply(200, headers={"ETag": '"v2"'}),
        Reply(200, b"v2 bytes", headers={"ETag": '"v2"'}),
    ]
    assert fetch_url("pet", spec, request, here) == first
    assert [s[0] for s in sent] == ["HEAD", "HEAD", "GET"]
    assert first.read_bytes() == b"v2 bytes"
