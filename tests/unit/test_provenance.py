"""Provenance: every piece of data a `Loaded` carries says where it came from and hashes the bytes it read.

Laws checked here, all offline: a file source names the file and its checksum computed at
read time, a url source names the URL as origin and the cache file as path, a fetched
station answer names the API call and the chronicle written to the cache, a cache hit
(grid or station) is hashed at read time even when its sidecar disagrees, an in-memory
answer gets a digest of its arrays, and the merge of several sources keeps the
provenance of each.
"""

from __future__ import annotations

import hashlib
import os
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.data import cache
from hydromodpy.data.source import (
    FileOptions,
    Loaded,
    Provenance,
    Record,
    Request,
    UrlOptions,
    source,
    url_source,
)
from hydromodpy.errors import DataError
from hydromodpy.io import sha256_file
from hydromodpy.pipeline.data import _merge

BOX = (0.0, 0.0, 10.0, 10.0)
START, END = datetime(2020, 1, 1), datetime(2020, 12, 31)


def request_of(variable: str, root: Path, **kw) -> Request:
    return Request(variable, root / "data" / variable, **kw)


def test_a_file_source_names_the_file_and_its_checksum(scratch):
    payload = b"datetime,value\n2020-01-01,1.0\n"
    (scratch / "in.csv").write_bytes(payload)

    @source("recharge", "file", kind="files")
    def read(spec, request, call):
        return Loaded("recharge", files=(Path(spec.path),))

    call = Call.local(scratch, data_root=scratch / "data")
    loaded = read(FileOptions(path="in.csv"), request_of("recharge", scratch), call)
    (one,) = loaded.provenance
    assert one.source == "recharge_file"  # the key of SOURCES
    assert one.origin == str(scratch / "in.csv")  # a file read is its own origin
    assert one.path == Path(scratch / "in.csv")
    assert one.sha256 == hashlib.sha256(payload).hexdigest() == sha256_file(scratch / "in.csv")
    assert one.read_at.tzinfo is None  # UTC, naive


def test_the_digest_is_computed_at_read_time_not_from_the_sidecar(scratch):
    """A file edited after its sidecar was written is hashed as it lies on disk."""
    root = scratch / "data"
    folder = root / "recharge"
    folder.mkdir(parents=True)
    path = folder / "recharge_file_A.csv"
    path.write_text("datetime,value\n2020-01-01,1.0\n")
    cache.record(
        root, path, variable="recharge", source="sim2"
    )  # a sidecar pinning the first digest

    @source("recharge", "file", kind="files")
    def read(spec, request, call):
        return Loaded("recharge", files=(path,))

    call = Call.local(scratch, data_root=root)
    (before,) = read(
        FileOptions(path="data:data/recharge/recharge_file_A.csv"),
        request_of("recharge", scratch),
        call,
    ).provenance
    path.write_text("datetime,value\n2020-01-01,2.0\n")  # same length, other bytes
    (after,) = read(
        FileOptions(path="data:data/recharge/recharge_file_A.csv"),
        request_of("recharge", scratch),
        call,
    ).provenance
    assert before.sha256 != after.sha256
    assert after.sha256 == sha256_file(path)  # the bytes read now, not the pinned digest
    assert after.sha256 != cache.read_sidecar(path).sha256


def test_a_url_source_names_the_url_as_origin_and_the_cache_file_as_path(scratch):
    payload = b"datetime,value\n2020-01-01,1.0\n"
    digest = hashlib.sha256(payload).hexdigest()
    folder = scratch / "data" / "recharge"
    folder.mkdir(parents=True)
    (folder / f"recharge_url_anyhost_{digest[:8]}.csv").write_bytes(payload)

    run = url_source(
        "recharge", lambda spec, request, call: Loaded("recharge", files=(Path(spec.path),))
    )
    url = "https://files.example/r.csv?product=pet&year=2020"
    spec = UrlOptions(url=url, sha256=digest)
    call = Call.bounded(scratch, hosts={"files.example"}, data_root=scratch / "data")
    loaded = run(spec, request_of("recharge", scratch), call)
    (one,) = loaded.provenance
    assert one.source == "recharge_url"
    assert one.origin == url  # the request, with its query, carries no secret
    assert one.path == folder / f"recharge_url_anyhost_{digest[:8]}.csv"
    assert one.sha256 == digest


def station_source():
    @source(
        "discharge",
        "hubeau",
        kind="points",
        period="required",
        hosts=("hubeau.eaufrance.fr",),
        license="etalab-2.0",
    )
    def hubeau(spec, request, call):
        days = np.arange(request.start, request.end + np.timedelta64(1, "D"), dtype="datetime64[D]")
        rec = Record(
            stamps=days.astype("datetime64[s]"),
            values=np.full(days.size, 2.0),
            unit="m3/s",
            source="hubeau",
            station_id="A",
            x=-1.5,
            y=48.0,
            crs="EPSG:4326",
        )
        return Loaded("discharge", records=(rec,))

    return hubeau


def test_a_fetched_station_names_the_api_call_and_its_chronicle(scratch):
    root = scratch / "data"
    call = Call.bounded(scratch, hosts=("hubeau.eaufrance.fr",), data_root=root)
    request = request_of("discharge", scratch, start=datetime(2020, 1, 1), end=datetime(2020, 1, 3))
    loaded = station_source()(FileOptions(stations=["A"]), request, call)
    (one,) = loaded.provenance
    assert one.source == "discharge_hubeau"
    assert "discharge_hubeau" in one.origin and "stations=['A']" in one.origin
    assert "2020-01-01..2020-01-03" in one.origin  # the API call with its parameters
    assert one.path == root / "discharge" / "discharge_hubeau_A_20200101_20200103_D.csv"
    assert one.path.is_file()
    assert one.sha256 == sha256_file(one.path)


def test_a_cached_station_answer_is_hashed_at_read_time(scratch):
    root = scratch / "data"
    online = Call.bounded(scratch, hosts=("hubeau.eaufrance.fr",), data_root=root)
    offline = Call.bounded(scratch, hosts=(), data_root=root)
    hubeau = station_source()
    spec = FileOptions(stations=["A"])
    request = request_of("discharge", scratch, start=datetime(2020, 1, 1), end=datetime(2020, 1, 3))
    hubeau(spec, request, online)
    (hit,) = hubeau(spec, request, offline).provenance
    assert hit.path == root / "discharge" / "discharge_hubeau_A_20200101_20200103_D.csv"
    assert hit.origin == str(hit.path)  # a cache hit: the file read is the origin
    assert hit.sha256 == sha256_file(hit.path)
    # same-size edit with an old mtime: the row is not stale, and the digest follows the bytes
    data = hit.path.read_bytes()
    hit.path.write_bytes(data.replace(b"2.0", b"9.0"))
    stamp = cache.sidecar_path_for(hit.path).stat().st_mtime - 10
    os.utime(hit.path, (stamp, stamp))
    (again,) = hubeau(spec, request, offline).provenance
    assert again.sha256 == sha256_file(hit.path) != hit.sha256
    assert again.sha256 != cache.read_sidecar(hit.path).sha256


def grid_cache(scratch):
    """A data root holding one cached grid, and the source that must not run."""
    import xarray as xr

    root = scratch / "data"
    folder = root / "pet"
    folder.mkdir(parents=True)
    time = np.arange("2020-01-01", "2020-01-11", dtype="datetime64[D]").astype("datetime64[ns]")
    ds = xr.Dataset({"pet": (("time", "y", "x"), np.ones((10, 2, 2)))}, coords={"time": time})
    ds["pet"].attrs["units"] = "mm/day"
    ds.attrs["crs"] = "EPSG:2154"
    ds.attrs["frequency"] = "D"
    path = folder / "pet_sim2_box_20200101_20201231.nc"
    ds.to_netcdf(path)
    cache.record(
        root,
        path,
        variable="pet",
        source="sim2",
        bbox=BOX,
        crs="EPSG:2154",
        date_start=datetime(2020, 1, 1),
        date_end=datetime(2020, 12, 31),
        frequency="D",
        unit="mm/day",
    )

    @source("pet", "sim2", kind="fields", selectors=("extent",))
    def sim2(spec, request, call):
        raise AssertionError("the cache must answer, the network must not be reached")

    return root, sim2, path


def test_a_cached_grid_gives_one_entry_per_file_hashed_at_read_time(scratch):
    root, sim2, path = grid_cache(scratch)

    def ask():
        request = request_of("pet", scratch, bbox=BOX, crs="EPSG:2154", start=START, end=END)
        return sim2(None, request, Call.bounded(scratch, hosts=(), data_root=root))

    first, second = ask(), ask()
    assert float(first.fields[0]["pet"].sum()) == 40.0 == float(second.fields[0]["pet"].sum())
    (one,) = first.provenance
    (two,) = second.provenance
    assert one.source == "pet_sim2"
    assert one.path == path and one.origin == str(path)  # a cache hit reads the file
    assert one.sha256 == two.sha256 == sha256_file(path)
    # same-size edit with an old mtime: not stale, and the digest follows the bytes read
    data = path.read_bytes()
    path.write_bytes(data[:100] + bytes([data[100] ^ 1]) + data[101:])
    stamp = cache.sidecar_path_for(path).stat().st_mtime - 10
    os.utime(path, (stamp, stamp))
    (third,) = ask().provenance
    assert third.sha256 == sha256_file(path) and third.sha256 != one.sha256
    assert third.sha256 != cache.read_sidecar(path).sha256


def test_a_fetched_grid_names_the_request_and_the_written_file(scratch):
    import xarray as xr

    root = scratch / "data"
    call = Call.bounded(scratch, hosts=("api.geosas.fr",), data_root=root)

    @source("pet", "sim2", kind="fields", selectors=("extent",), hosts=("api.geosas.fr",))
    def sim2(spec, request, call):
        time = np.arange("2020-01-01", "2020-01-11", dtype="datetime64[D]").astype("datetime64[ns]")
        ds = xr.Dataset({"pet": (("time", "y", "x"), np.ones((10, 2, 2)))}, coords={"time": time})
        ds["pet"].attrs["units"] = "mm/day"
        ds.attrs["crs"] = "EPSG:2154"
        ds.attrs["frequency"] = "D"
        return Loaded("pet", fields=(ds,))

    request = request_of("pet", scratch, bbox=BOX, crs="EPSG:2154", start=START, end=END)
    loaded = sim2(None, request, call)
    (one,) = loaded.provenance
    assert one.source == "pet_sim2"
    assert (
        "pet_sim2" in one.origin and "box=" in one.origin and "2020-01-01..2020-12-31" in one.origin
    )
    assert one.path == root / "pet" / f"pet_sim2_{cache.bbox_hash(BOX)}_20200101_20201231.nc"
    assert one.path.is_file() and one.sha256 == sha256_file(one.path)


def test_an_in_memory_answer_gets_a_digest_of_its_arrays(scratch):
    days = np.arange("2020-01-01", "2020-01-04", dtype="datetime64[D]").astype("datetime64[s]")

    @source("sea_level", "constant", kind="files", period="required")
    def constant(spec, request, call):
        return Loaded(
            "sea_level",
            records=(
                Record(
                    stamps=days,
                    values=np.zeros(days.size),
                    unit="m",
                    source="constant",
                    station_id="constant",
                ),
            ),
        )

    request = request_of("sea_level", scratch, start=datetime(2020, 1, 1), end=datetime(2020, 1, 3))
    loaded = constant(None, request, Call.local(scratch, data_root=scratch / "data"))
    (one,) = loaded.provenance
    assert one.source == "sea_level_constant"
    assert one.path is None  # held in memory, no file
    assert one.sha256 == hashlib.sha256(days.tobytes() + np.zeros(3).tobytes() + b"m").hexdigest()
    assert len(one.sha256) == 64


def test_a_source_that_returns_data_but_names_no_file_is_refused(scratch):
    from hydromodpy.terrain.dem import Raster

    @source("dem", "file", kind="files")
    def read(spec, request, call):
        return Loaded(
            "dem",
            rasters=(
                Raster(np.zeros((2, 2)), (1.0, 0.0, 0.0, 0.0, -1.0, 0.0), "EPSG:2154", -9999.0),
            ),
        )

    with pytest.raises(DataError, match="named no file it read") as raised:
        read(None, request_of("dem", scratch), Call.local(scratch, data_root=scratch / "data"))
    assert raised.value.code == "E209"


def test_the_merge_of_several_sources_keeps_the_provenance_of_each():
    stamp = datetime(2026, 12, 21, 12, 0, 0)
    first = Loaded(
        "pet", provenance=(Provenance("pet_file", "a.csv", stamp, "aa" * 32, Path("a.csv")),)
    )
    second = Loaded(
        "pet", provenance=(Provenance("pet_sim2", "b.nc", stamp, "bb" * 32, Path("b.nc")),)
    )
    merged = _merge("pet", [first, second])
    assert {(p.source, p.origin, p.path) for p in merged.provenance} == {
        ("pet_file", "a.csv", Path("a.csv")),
        ("pet_sim2", "b.nc", Path("b.nc")),
    }
