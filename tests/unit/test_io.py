"""io: atomic writes, canonical JSON, digests, stored documents, Parquet and the file lock."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from hydromodpy import io
from hydromodpy.errors import StoreError
from hydromodpy.platform import host_name

# -- Atomic writes ---------------------------------------------------------------


def test_atomic_write_creates_the_folder_and_replaces_the_file(scratch):
    target = scratch / "a" / "b" / "f.bin"
    assert io.atomic_write_bytes(target, b"one") == target
    assert target.read_bytes() == b"one"
    io.atomic_write_text(target, "deux é")
    assert target.read_text(encoding="utf-8") == "deux é"
    assert [p.name for p in target.parent.iterdir()] == ["f.bin"]  # no sibling left


def test_a_failed_write_keeps_the_old_file_and_leaves_no_sibling(scratch):
    target = scratch / "f.bin"
    target.write_bytes(b"old")
    with pytest.raises(TypeError):
        io.atomic_write_bytes(target, "not bytes")  # type: ignore[arg-type]
    assert target.read_bytes() == b"old"
    assert [p.name for p in scratch.iterdir()] == ["f.bin"]


def test_a_reader_sees_the_old_file_or_the_new_one_never_half_of_one(scratch):
    target = scratch / "f.bin"
    first, second = b"a" * 400_000, b"b" * 400_000
    io.atomic_write_bytes(target, first)
    stop = threading.Event()
    seen: set[bytes] = set()

    def read():
        while not stop.is_set():
            seen.add(target.read_bytes())

    reader = threading.Thread(target=read)
    reader.start()
    for i in range(40):
        io.atomic_write_bytes(target, second if i % 2 == 0 else first)
    stop.set()
    reader.join()
    assert seen <= {first, second}


# -- Canonical JSON and digests --------------------------------------------------


@pytest.mark.parametrize(
    ("obj", "text", "digest"),
    [
        # Each row is a canonical text and its SHA-256, computed by hand with sha256sum.
        (
            {"b": 1, "a": [3, 2, {"z": None, "y": True}]},
            '{"a":[3,2,{"y":true,"z":null}],"b":1}',
            "33bef542086bfa877f726360f91097533ce98bb9c4a54e5051b8fd1940d9456d",
        ),
        (
            {"s": {3, 1, 2}},
            '{"s":[1,2,3]}',
            "ff271876d4224d5230212cb4b1c2670e9a64abf76558e6ce5c8ec36dbec7601a",
        ),
        (
            {"t": (1, 2)},
            '{"t":[1,2]}',
            "ffe123b7f9907d93f3878dc605913bd7b83eed2938122e84abff011238e727d8",
        ),
        (
            {"é": "ü"},
            '{"é":"ü"}',
            "7ab44b65251d851ae53c921c1aec83b09b135bcf2c26bcfa8cdb3568229d52b8",
        ),
        (
            {2: "x", 1: "y"},
            '{"1":"y","2":"x"}',
            "171be8b48d7ab9d7d4b9a4ea7e61001f7efed91eb363a2e43a4f6e55b53b8647",
        ),
        ([], "[]", "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"),
        (1.5, "1.5", "9f29a130438b81170b92a42650f9a94291ecad60bd47af2a3886e75f7f728725"),
    ],
)
def test_canonical_json_and_value_digest(obj, text, digest):
    assert io.canonical_json(obj) == text
    assert io.sha256_value(obj) == digest


def test_canonical_json_with_indent():
    # The same document, written with indent=2.
    assert (
        io.canonical_json({"b": 1, "a": [1]}, indent=2) == '{\n  "a": [\n    1\n  ],\n  "b": 1\n}'
    )


def test_canonical_json_reads_numpy_and_paths():
    obj = {"n": np.float64(2.5), "i": np.int32(3), "a": np.arange(3), "p": Path("x/y")}
    assert io.canonical_json(obj) == '{"a":[0,1,2],"i":3,"n":2.5,"p":"x/y"}'


def test_the_digest_does_not_depend_on_the_order_of_keys():
    assert io.sha256_value({"a": 1, "b": 2}) == io.sha256_value({"b": 2, "a": 1})
    assert io.sha256_value({"a": 1}) != io.sha256_value({"a": 1, "b": 2})


@pytest.mark.parametrize(
    ("data", "digest"),
    [
        (b"abc", "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"),
        (b"", "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"),
    ],
)
def test_sha256_file(scratch, data, digest):
    path = scratch / "f"
    path.write_bytes(data)
    assert io.sha256_file(path) == digest


# -- Stored documents ------------------------------------------------------------


def test_a_document_round_trips_with_its_schema_and_version(scratch):
    path = scratch / "d" / "outcome.json"
    io.write_document(path, {"status": "completed", "n": 3}, "hydromodpy.outcome", "1")
    text = path.read_text(encoding="utf-8")
    assert text.endswith("}\n")
    assert json.loads(text) == {
        "schema": "hydromodpy.outcome",
        "version": "1",
        "status": "completed",
        "n": 3,
    }
    assert io.read_document(path, "hydromodpy.outcome", version="1")["n"] == 3
    assert io.read_document(path, "hydromodpy.outcome")["version"] == "1"


@pytest.mark.parametrize("key", ["schema", "version"])
def test_a_document_cannot_set_its_own_schema_or_version(scratch, key):
    with pytest.raises(StoreError, match="HMPY.E800"):
        io.write_document(scratch / "d.json", {key: "x"}, "s", "1")


@pytest.mark.parametrize(
    ("stored", "expected", "words"),
    [
        ({"schema": "other", "version": "1"}, "1", "has schema 'other'"),
        ({"version": "1"}, "1", "has schema None"),
        ({"schema": "s"}, "1", "has no version"),
        ({"schema": "s", "version": "2"}, "1", "upgrade HydroModPy"),
        ({"schema": "s", "version": "1.10"}, "1.9", "upgrade HydroModPy"),
        ({"schema": "s", "version": "1"}, "2", "run again"),
        ([1, 2], "1", "has schema None"),
    ],
)
def test_a_document_of_another_schema_or_version_is_refused(scratch, stored, expected, words):
    path = scratch / "d.json"
    path.write_text(json.dumps(stored), encoding="utf-8")
    with pytest.raises(StoreError, match=r"^HMPY\.E824: .*" + words):
        io.read_document(path, "s", version=expected)


def test_a_document_that_is_not_json_or_absent(scratch):
    path = scratch / "d.json"
    path.write_text("{ cut", encoding="utf-8")
    with pytest.raises(StoreError, match="HMPY.E800"):
        io.read_document(path, "s")
    with pytest.raises(FileNotFoundError):
        io.read_document(scratch / "absent.json", "s")


# -- Parquet ---------------------------------------------------------------------


def test_write_parquet_with_metadata(scratch):
    import pandas as pd
    import pyarrow.parquet as pq

    frame = pd.DataFrame({"t": [0.0, 1.0, 2.0], "q": [1.5, 2.5, 3.5], "id": ["a", "b", "c"]})
    path = scratch / "t" / "table.parquet"
    io.write_parquet(path, frame, {"hmp.schema": "hydromodpy.budget.v1", "hmp.units": "m3/s"})
    pd.testing.assert_frame_equal(pd.read_parquet(path), frame)
    assert io.read_parquet_metadata(path) == {
        "hmp.schema": "hydromodpy.budget.v1",
        "hmp.units": "m3/s",
    }
    assert pq.ParquetFile(path).metadata.row_group(0).column(0).compression == "ZSTD"
    assert [p.name for p in path.parent.iterdir()] == ["table.parquet"]


def test_write_parquet_replaces_the_table_whole(scratch):
    import pandas as pd

    path = scratch / "t.parquet"
    io.write_parquet(path, pd.DataFrame({"a": [1]}), {"k": "old"})
    io.write_parquet(path, pd.DataFrame({"a": [1, 2]}), {"k": "new"})
    assert len(pd.read_parquet(path)) == 2
    assert io.read_parquet_metadata(path) == {"k": "new"}


# -- File lock -------------------------------------------------------------------


def write_lock(path: Path, *, pid: int, host: str, created: float) -> None:
    path.write_text(
        json.dumps({"pid": pid, "host": host, "created": created, "token": "t0"}),
        encoding="utf-8",
    )


def dead_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def test_a_lock_is_taken_and_released(scratch):
    path = scratch / "locks" / "x.lock"
    with io.file_lock(path) as info:
        assert path.exists()
        assert (info.pid, info.host) == (os.getpid(), host_name())
        assert io.lock_is_mine(path, info)
    assert [p.name for p in path.parent.iterdir()] == []


def test_a_held_lock_refuses_a_second_holder_after_the_timeout(scratch):
    path = scratch / "x.lock"
    with io.file_lock(path):
        started = time.monotonic()
        with pytest.raises(StoreError, match=rf"^HMPY\.E804: .*pid {os.getpid()} on "):
            with io.file_lock(path, timeout_s=0.2):
                pytest.fail("the second holder got the lock")
        assert 0.2 <= time.monotonic() - started < 5
    with io.file_lock(path, timeout_s=0.2):
        pass


@pytest.mark.parametrize(
    ("holder", "age_s", "stale_after_s", "taken"),
    [
        ("dead", 0, 3600, True),  # its holder died on this host
        ("alive", 0, 3600, False),  # its holder runs
        ("alive", 100, 10, True),  # it is older than the stale age
        ("other", 0, 3600, False),  # a process of another host is never judged
        ("other", 100, 10, True),
    ],
)
def test_a_stale_lock_is_taken_back(scratch, holder, age_s, stale_after_s, taken):
    path = scratch / "x.lock"
    pid = dead_pid() if holder == "dead" else os.getpid()
    host = "another-host" if holder == "other" else host_name()
    write_lock(path, pid=pid, host=host, created=time.time() - age_s)
    if taken:
        with io.file_lock(path, timeout_s=0.5, stale_after_s=stale_after_s) as info:
            assert info.pid == os.getpid()
    else:
        with pytest.raises(StoreError, match="HMPY.E804"):
            with io.file_lock(path, timeout_s=0.1, stale_after_s=stale_after_s):
                pass


@pytest.mark.parametrize(("age_s", "taken"), [(0, False), (10, True)])
def test_a_lock_file_that_does_not_read_is_stale_past_five_seconds(scratch, age_s, taken):
    path = scratch / "x.lock"
    path.write_text("")  # a writer that died between creating the file and writing it
    old = time.time() - age_s
    os.utime(path, (old, old))
    if taken:
        with io.file_lock(path, timeout_s=0.5):
            pass
    else:
        with pytest.raises(StoreError, match="HMPY.E804"):
            with io.file_lock(path, timeout_s=0.1):
                pass


def test_a_lock_taken_back_is_left_to_its_new_holder(scratch):
    path = scratch / "x.lock"
    with io.file_lock(path) as info:
        write_lock(path, pid=os.getpid(), host=host_name(), created=time.time())
        assert not io.lock_is_mine(path, info)
    assert path.exists()  # the other holder's file is not removed by our release


def test_renew_dates_the_lock_again_and_leaves_a_taken_lock_alone(scratch):
    path = scratch / "x.lock"
    with io.file_lock(path) as info:
        time.sleep(0.05)
        fresh = io.renew_lock(path, info)
        assert fresh.created > info.created
        assert fresh.token == info.token
        assert io.lock_is_mine(path, fresh)
        write_lock(path, pid=1, host="x", created=1.0)
        assert io.renew_lock(path, fresh) == fresh
        assert json.loads(path.read_text())["pid"] == 1


def test_a_lock_serialises_a_read_modify_write_of_a_file(scratch):
    counter, lock = scratch / "counter.txt", scratch / "counter.lock"
    counter.write_text("0")
    errors: list[BaseException] = []

    def work():
        try:
            for _ in range(20):
                with io.file_lock(lock, timeout_s=60):
                    value = int(counter.read_text())
                    counter.write_text(str(value + 1))
        except BaseException as error:  # reported to the test below
            errors.append(error)

    threads = [threading.Thread(target=work) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert counter.read_text() == "120"
    assert not lock.exists()
