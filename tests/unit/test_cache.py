"""The data cache, its sidecars, the unit conversions and the network client.

Expected values come from the v2 (`bbox_hash`, `convert_value`, the golden sidecars of
`tests/regression/data/test_sidecar_golden.py`). The network client is played against a
fake transport under `requests.Session.request`, so no connection is opened.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Bounds, Call
from hydromodpy.data import cache, http
from hydromodpy.data.source import INTERNAL_UNIT, LICENCES, Request, Window, convert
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
        cache.grid_name("etp", "sim2", BOXES[0][0], D(2015, 1, 1), D(2020, 12, 31)),
        "etp_sim2_2a58bb92_20150101_20201231.nc",
    ),
    (cache.grid_name("etp", "sim2", None, None, None), "etp_sim2.nc"),
    (cache.chronicle_stem("water_quality", "hubeau", "J7083-110"), "waterquality_hubeau_J7083_110"),
    (
        cache.chronicle_name("hydrometry_hubeau_J001401001", D(2015, 1, 1), D(2020, 12, 31), "D"),
        "hydrometry_hubeau_J001401001_20150101_20201231_D.csv",
    ),
    (cache.loc_name("hydrometry", "hubeau"), "hydrometry_hubeau_LOC.csv"),
    (
        cache.empty_path_for(Path("d"), "hydrometry_hubeau_B").as_posix(),
        "d/hydrometry_hubeau_B_empty.csv",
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


def test_the_tables_are_consistent():
    assert INTERNAL_UNIT["etp"] == "mm/day" and INTERNAL_UNIT["hydrometry"] == "m3/s"
    assert LICENCES["hubeau"] == "etalab-2.0" and LICENCES["osm"] == "ODbL-1.0"
    for unit in INTERNAL_UNIT.values():
        convert(1.0, unit, unit)


@pytest.mark.parametrize(
    ("fields", "said"),
    [
        ({"date_start": "2020-01-01"}, "date_end is missing"),
        ({"date_start": "2020-02-01", "date_end": "2020-01-01"}, "must be before"),
    ],
)
def test_a_window_needs_both_dates_in_order(fields, said):
    with pytest.raises(ValueError, match=said):
        Window(**fields)
    assert Window(date_start="2020-01-01", date_end="2020-02-01").date_end == "2020-02-01"


# -- the sidecar ------------------------------------------------------------------------------------

PAYLOAD_SHA = "239f59ed55e737c77147cf55ad0c1b030b6d7ee748a7426952f9b852d5a935e5"
GOLDEN_STATION = f"""{{
  "bbox": [
    -1.5,
    48.0,
    -1.5,
    48.0
  ],
  "bytes": 7,
  "crs": "EPSG:4326",
  "date_end": "2020-12-31T00:00:00",
  "date_start": "2020-01-01T00:00:00",
  "fetched_at": null,
  "frequency": "D",
  "license": "etalab-2.0",
  "notes": null,
  "product": "QmnJ",
  "sha256": "{PAYLOAD_SHA}",
  "source": "hubeau",
  "source_unit": "L/s",
  "station_id": "ST_A",
  "unit": "m3/s",
  "variable": "hydrometry"
}}
"""
GOLDEN_GRID = f"""{{
  "bbox": [
    0.0,
    43.0,
    5.0,
    48.0
  ],
  "bytes": 7,
  "crs": null,
  "date_end": "2024-12-31T00:00:00",
  "date_start": "2019-01-01T00:00:00",
  "fetched_at": null,
  "license": "etalab-2.0",
  "notes": null,
  "sha256": "{PAYLOAD_SHA}",
  "source": "sim2",
  "variable": "precipitation"
}}
"""
GOLDEN_EMPTY = """{
  "asked_window": [
    "2021-01-01T00:00:00",
    "2021-12-31T00:00:00"
  ],
  "bbox": null,
  "crs": null,
  "empty": true,
  "fetched_at": null,
  "license": "etalab-2.0",
  "notes": null,
  "source": "hubeau",
  "station_id": "ST_B",
  "variable": "hydrometry"
}
"""


def test_the_sidecars_match_the_golden_bytes_of_the_v2(scratch):
    root = scratch / "data"
    station = root / "hydrometry" / "hydrometry_hubeau_ST_A_20200101_20201231_D.csv"
    grid = root / "precipitation" / "grid.nc"
    for path in (station, grid):
        path.parent.mkdir(parents=True)
        path.write_text("payload")
    cache.record(
        root,
        station,
        variable="hydrometry",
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
    cache.record(
        root,
        grid,
        variable="precipitation",
        source="sim2",
        bbox=(0.0, 43.0, 5.0, 48.0),
        date_start=D(2019, 1, 1),
        date_end=D(2024, 12, 31),
        license="etalab-2.0",
    )
    empty = cache.empty_path_for(root / "hydrometry", "hydrometry_hubeau_ST_B")
    cache.record_empty(
        root,
        empty,
        variable="hydrometry",
        source="hubeau",
        station_id="ST_B",
        asked_window=(D(2021, 1, 1), D(2021, 12, 31)),
        license="etalab-2.0",
    )
    assert cache.sidecar_path_for(station).read_text() == GOLDEN_STATION
    assert cache.sidecar_path_for(grid).read_text() == GOLDEN_GRID
    assert cache.sidecar_path_for(empty).read_text() == GOLDEN_EMPTY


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


def test_the_example_sidecar_of_the_v2_is_a_row():
    folder = Path("/home/bb/.cache/hmp-frozen/74654eb1d/examples/data/etp")
    if not folder.is_dir():
        pytest.skip("the v2 examples are not on this machine")
    rows = cache.scan(folder.parent).select("etp", "sim2")
    assert len(rows) == 4
    one = next(r for r in rows if r.path.name == "etp_sim2_2a58bb92_20150101_20201231.nc")
    assert one.bbox == BOXES[0][0] and one.bytes == 129868 and one.unit == "mm/day"
    assert one.fetched_at == D(2026, 12, 1, 12, 15, 9, 299374, tzinfo=UTC)


def test_a_sidecar_of_a_pre_release_names_a_user_file(scratch):
    path = scratch / "d" / "a.csv"
    path.parent.mkdir()
    path.write_text("x")
    cache.sidecar_path_for(path).write_text('{"source": "custom", "notes": null}')
    index = cache.scan(scratch)
    assert index.rows == () and index.user_files == (path.resolve(),)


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
    folder = root / "etp"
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
            variable="etp",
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
    found = cache.find(cache.scan(root), "etp", "sim2", **ask)
    assert (None if found is None else found.path.stem) == expected


def test_find_by_station_sees_an_empty_row_and_a_box_search_does_not(filled):
    root, _ = filled
    stem = cache.chronicle_stem("etp", "sim2", "B")
    cache.record_empty(
        root,
        cache.empty_path_for(root / "etp", stem),
        variable="etp",
        source="sim2",
        station_id="B",
        asked_window=(D(2015, 1, 1), D(2020, 12, 31)),
    )
    index = cache.scan(root)
    assert cache.find(index, "etp", "sim2", station_id="B").empty
    assert cache.find(index, "etp", "sim2", station_id="B", start=D(2010, 1, 1)) is None
    assert not cache.find(index, "etp", "sim2", bbox=(1, 1, 2, 2)).empty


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
    (root / "etp" / "manifest.json").write_text("{}")
    (root / "blobs").mkdir()
    (root / "blobs" / "b.nc.json").write_text('{"source": "x", "variable": "v"}')
    index = cache.scan(root)
    assert {r.path.stem for r in index.rows} == {"new", "small"}
    assert [p.name for p in index.orphans] == ["old.nc.json"]
    assert index.lines()[0].endswith("its file is gone, so it is no row.")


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
    folder = root / "etp"
    big = folder / "big.nc"
    big.write_text("big")
    keep = cache.record(
        root,
        big,
        variable="etp",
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


def test_prune_keeps_what_is_cited_and_what_is_young(filled):
    root, kept = filled
    now = D(2026, 8, 1)
    report = cache.prune(root, keep={kept["old"].sha256}, older_than_days=60, dry_run=True, now=now)
    assert [p.stem for p in report.removed] == ["new"]
    assert [p.stem for p in report.kept_cited] == ["old"] and report.dry_run
    assert len(cache.scan(root).rows) == 3
    report = cache.prune(root, keep=set(), older_than_days=60, delete_files=True, now=now)
    assert sorted(p.stem for p in report.removed) == ["new", "old"]
    assert [r.path.stem for r in cache.scan(root).rows] == ["small"]


def test_a_user_file_is_counted_and_never_pruned(scratch):
    path = scratch / "mine.csv"
    path.write_text("1")
    cache.write_sidecar(path, cache.Sidecar(source="file", variable="v", bytes=1))
    report = cache.prune(scratch, keep=set())
    assert report.user_files == 1 and path.exists()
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
    with pytest.raises(DataError, match="failed after 5 attempts") as raised:
        http.get(call(), "https://a.example/x", backoff=1.0)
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
    request = Request("etp", root / "etp")
    here = Call.bounded(scratch, hosts={"a.example"}, data_root=root)
    spec = UrlOptions(url="https://a.example/dem.tif", license="CC-BY-4.0")
    queue += [
        Reply(200, headers={"ETag": '"v1"'}),
        Reply(200, b"v1 bytes", headers={"ETag": '"v1"'}),
    ]
    first = fetch_url("etp", spec, request, here)
    assert first.name.startswith("etp_url_a-example_") and first.suffix == ".tif"
    (row,) = cache.scan(root).rows
    assert (row.origin, row.etag, row.license) == (spec.url, '"v1"', "CC-BY-4.0")

    sent.clear()
    queue[:] = [Reply(200, headers={"ETag": '"v1"'})]
    assert fetch_url("etp", spec, request, here) == first
    assert [s[0] for s in sent] == ["HEAD"]  # revalidated, not downloaded

    sent.clear()
    queue[:] = [
        Reply(200, headers={"ETag": '"v2"'}),
        Reply(200, b"v2 bytes", headers={"ETag": '"v2"'}),
    ]
    assert fetch_url("etp", spec, request, here) == first
    assert [s[0] for s in sent] == ["HEAD", "HEAD", "GET"]
    assert first.read_bytes() == b"v2 bytes"
