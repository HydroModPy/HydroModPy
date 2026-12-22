"""Refusals of the data layer: the lockfile of a frozen run, hosts, URLs, requests, sidecars.

One input per row with its error class, code and sentence. No test opens the network:
a refusal comes before any connection.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.api import verbs
from hydromodpy.call import Call
from hydromodpy.data import cache, http, lock
from hydromodpy.data.source import (
    FileOptions,
    Loaded,
    Request,
    UrlOptions,
    fetch_url,
    source,
    url_source,
)
from hydromodpy.errors import ConfigError, DataError, StoreError
from hydromodpy.io import sha256_file
from tests.small_project import TEXT, small_file


class Spec(FileOptions):
    product: str | None = None


# -- a frozen run ----------------------------------------------------------------------------------


@pytest.fixture
def frozen(scratch: Path):
    """A project whose lockfile pins station A and the user file `inputs/dem.tif`."""
    project = scratch / "project"
    root = project / "data"
    folder = root / "discharge"
    folder.mkdir(parents=True)
    chronicle = folder / "discharge_hubeau_A_2000.csv"
    chronicle.write_text("datetime,value\n2000-01-01,1.0\n")
    cache.record(root, chronicle, variable="discharge", source="hubeau", station_id="A")
    mine = project / "inputs" / "dem.tif"
    mine.parent.mkdir()
    mine.write_bytes(b"dem")
    user = lock.user_file_input(mine, variable="dem", project_root=project)
    pin = lock.lock_project(lock.lockfile_path(project), root, user_files=[user])
    call = Call(**{**Call.local(project, data_root=root).__dict__, "lock": pin})
    return root, lock.locked_of(call)


def find(root: Path, locked, station: str):
    return cache.find(cache.scan(root), "discharge", "hubeau", station_id=station, locked=locked)


def record(root: Path, locked, station: str) -> None:
    path = root / "discharge" / f"discharge_hubeau_{station}_2000.csv"
    path.write_text("datetime,value\n")
    cache.record(
        root, path, variable="discharge", source="hubeau", station_id=station, locked=locked
    )


def row_not_pinned(root, locked):
    record(root, None, "B")
    find(root, locked, "B")


def other_bytes(root, locked):
    path = root / "discharge" / "discharge_hubeau_A_2000.csv"
    path.write_text("datetime,value\n2000-01-01,2.0\n")
    side = cache.read_sidecar(path)
    cache.write_sidecar(path, side.model_copy(update={"sha256": sha256_file(path)}))
    find(root, locked, "A")


def empty_answer(root, locked):
    cache.record_empty(
        root,
        cache.empty_path_for(root / "discharge", "discharge_hubeau_C"),
        variable="discharge",
        source="hubeau",
        station_id="C",
        locked=locked,
    )


def frozen_call(root: Path, locked) -> Call:
    project = root.parent
    return Call(**{**Call.local(project, data_root=root).__dict__, "lock": locked.path})


def read_user_file(path: Path, root: Path, locked) -> None:
    """Run a `file` source over one user file under the frozen call."""

    @source("dem", "file", kind="files")
    def read(spec, request, call):
        return Loaded("dem", files=(path,))

    read(FileOptions(path=path), Request("dem", root / "dem"), frozen_call(root, locked))


def user_file_other_bytes(root, locked):
    mine = root.parent / "inputs" / "dem.tif"
    mine.write_bytes(b"other dem")
    read_user_file(mine, root, locked)


def user_file_nobody_pinned(root, locked):
    other = root.parent / "inputs" / "other.tif"
    other.write_bytes(b"other")
    read_user_file(other, root, locked)


def empty_where_file_is_pinned(root, locked):
    cache.record_empty(
        root,
        cache.empty_path_for(root / "discharge", "discharge_hubeau_A"),
        variable="discharge",
        source="hubeau",
        station_id="A",
    )
    find(root, locked, "A")


def empty_nobody_pinned(root, locked):
    cache.record_empty(
        root,
        cache.empty_path_for(root / "discharge", "discharge_hubeau_Q"),
        variable="discharge",
        source="hubeau",
        station_id="Q",
    )
    find(root, locked, "Q")


FROZEN = [
    pytest.param(
        lambda r, k: find(r, k, "Z"),
        "Frozen data mode forbids cache misses: discharge/hubeau/Z is absent from the data cache",
        id="a miss",
    ),
    pytest.param(
        row_not_pinned, "forbids data cache rows absent from hydromodpy.lock", id="a row not pinned"
    ),
    pytest.param(
        other_bytes, "detected a SHA-256 mismatch for discharge/hubeau/A", id="other bytes"
    ),
    pytest.param(
        lambda r, k: record(r, k, "B"),
        "forbids registering a downloaded artefact absent from hydromodpy.lock",
        id="a new record",
    ),
    pytest.param(
        empty_answer,
        "forbids registering a downloaded artefact absent from hydromodpy.lock",
        id="a new empty answer",
    ),
    pytest.param(
        lambda r, k: lock.reject_frozen(k, "forbids a download: discharge/hubeau/A is asked"),
        "Frozen data mode forbids a download: discharge/hubeau/A is asked",
        id="a download",
    ),
    pytest.param(
        user_file_other_bytes,
        "forbids a user file whose SHA-256 does not match",
        id="user file bytes",
    ),
    pytest.param(
        user_file_nobody_pinned,
        "forbids a user file absent from hydromodpy.lock: dem/file/",
        id="user file not pinned",
    ),
    pytest.param(
        empty_where_file_is_pinned,
        "found an empty answer for discharge/hubeau/A, and hydromodpy.lock pins the file",
        id="empty where a file is pinned",
    ),
    pytest.param(
        empty_nobody_pinned, r"discharge/hubeau/Q \(an empty answer\)", id="empty not pinned"
    ),
]


@pytest.mark.parametrize(("act", "said"), FROZEN)
def test_a_frozen_run_refuses_what_its_lockfile_does_not_pin(
    frozen, act: Callable[[Path, lock.LockedInputs], object], said: str
):
    root, locked = frozen
    with pytest.raises(DataError, match=said) as raised:
        act(root, locked)
    assert raised.value.code == "E210"
    assert str(raised.value).startswith("HMPY.E210: ")


def test_a_file_found_where_the_lockfile_pins_an_empty_answer_is_refused(scratch):
    root = scratch / "data"
    path = root / "h" / "h_s_A_2000.csv"
    path.parent.mkdir(parents=True)
    path.write_text("x")
    cache.record_empty(
        root, cache.empty_path_for(path.parent, "h_s_A"), variable="h", source="s", station_id="A"
    )
    pin = lock.lock_project(scratch / "hydromodpy.lock", root)
    cache.record(root, path, variable="h", source="s", station_id="A")
    locked = lock.LockedInputs(scratch, pin, tuple(lock.read_inputs(pin)))
    with pytest.raises(DataError, match="pins an empty answer for it") as raised:
        cache.find(cache.scan(root), "h", "s", station_id="A", locked=locked)
    assert raised.value.code == "E210"


def test_a_frozen_call_without_its_lockfile_is_refused(scratch):
    call = Call(**{**Call.local(scratch).__dict__, "lock": scratch / "hydromodpy.lock"})
    with pytest.raises(DataError, match="requires an existing lockfile") as raised:
        lock.locked_of(call)
    assert raised.value.code == "E210"


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ('schema = "hydromodpy.lock.v3"\n', "hydromodpy.lock.v3"),
        ('schema = "hydromodpy.lock.v1"\n', "hydromodpy.lock.v1"),
        ("input = []\n", "has schema None"),
    ],
)
def test_a_lockfile_of_another_version_is_refused(scratch, text, said):
    path = scratch / "hydromodpy.lock"
    path.write_text(text)
    with pytest.raises(StoreError, match=said) as raised:
        lock.read_inputs(path)
    assert raised.value.code == "E824"
    assert "Write it again with `hmp lock`." in str(raised.value)


# -- hosts and URLs ---------------------------------------------------------------------------------


def request(root: Path, **kw) -> Request:
    return Request("discharge", root / "discharge", **kw)


def test_a_host_outside_the_bounds_is_refused_before_the_source_runs(scratch):
    ran: list = []

    @source("discharge", "hubeau", hosts=("hubeau.eaufrance.fr", "other.example"), kind="files")
    def hubeau(spec, request, call):
        ran.append(1)
        return Loaded("discharge")

    call = Call.bounded(scratch, hosts={"geo.example"})
    with pytest.raises(
        ConfigError, match="asking discharge_hubeau: the host 'hubeau.eaufrance.fr'"
    ) as e:
        hubeau(Spec(), request(scratch), call)
    assert e.value.code == "E107" and "--allow-host" in str(e.value) and ran == []
    offline = Call.bounded(scratch, hosts=())
    with pytest.raises(ConfigError, match="none: this call is offline"):
        hubeau(Spec(), request(scratch), offline)


def test_a_source_that_names_no_host_is_not_checked_by_the_wrapper(scratch):
    """The wrapper checks only the declared hosts; the HTTP client guards each request."""
    ran: list = []

    @source("discharge", "hubeau", kind="files")
    def hubeau(spec, request, call):
        ran.append(1)
        return Loaded("discharge")

    hubeau(Spec(), request(scratch), Call.bounded(scratch, hosts=()))
    assert ran == [1]


URLS = [
    ("ftp://example.com/f.tif", "scheme 'ftp' is not supported"),
    ("file:///tmp/dem.tif", "scheme 'file' is not supported"),
    ("http://example.com/f.tif", "uses http without a pinned sha256"),
    ("https://user:pass@example.com/f.tif", "embedded credentials"),
    ("https://admin@example.com/f.tif", "embedded credentials"),
    ("https://example.com/f.tif?X-Amz-Signature=1", "signature parameter 'X-Amz-Signature'"),
    ("https://example.com/f.tif?Token=s", "signature parameter 'Token'"),
    ("https:///f.tif", "names no host"),
]


@pytest.mark.parametrize(("url", "said"), URLS)
def test_a_url_that_breaks_a_rule_is_refused(scratch, url, said):
    with pytest.raises(ConfigError, match=said) as raised:
        http.guard_url(Call.local(scratch), url, resolve_dns=False)
    assert raised.value.code == "E107"


def test_http_is_refused_without_a_pinned_sha256_before_any_connection(scratch):
    with pytest.raises(ConfigError, match="uses http without a pinned sha256") as raised:
        http.download(Call.local(scratch), "http://example.com/f.tif", scratch / "f.tif")
    assert raised.value.code == "E107" and not (scratch / "f.tif").exists()


def test_a_download_from_a_host_the_call_does_not_allow_is_refused(scratch):
    with pytest.raises(ConfigError, match="the host 'example.com' is not allowed") as raised:
        http.download(
            Call.bounded(scratch, hosts={"other.example"}), "https://example.com/f", scratch / "f"
        )
    assert raised.value.code == "E107"
    with pytest.raises(ConfigError, match="the host 'example.com' is not allowed"):
        http.get(Call.bounded(scratch, hosts=()), "https://example.com/f")


@pytest.mark.parametrize(
    ("fields", "said"),
    [
        ({"url": "http://example.com/f"}, "uses http without a pinned sha256"),
        ({"url": "https://example.com/f", "sha256": "abc"}, "String should match pattern"),
        ({"url": "https://example.com/f", "extra": 1}, "Extra inputs are not permitted"),
        ({}, "Field required"),
    ],
)
def test_the_options_of_a_url_source_are_refused_at_reading(fields, said):
    with pytest.raises(ValueError, match=said):
        UrlOptions(**fields)
    UrlOptions(url="http://example.com/f", sha256="a" * 64)


def test_a_url_source_serves_only_the_host_of_its_url(scratch):
    reads: list = []
    run = url_source("pet", lambda spec, request, call: reads.append(spec) or Loaded("pet"))
    spec = UrlOptions(url="https://data.example/f.nc")
    req = Request("pet", scratch / "pet")
    with pytest.raises(ConfigError, match="the host 'data.example' is not allowed"):
        run(spec, req, Call.bounded(scratch, hosts={"other.example"}))
    assert reads == []


def test_a_frozen_run_never_downloads_a_url(scratch):
    pin = scratch / "hydromodpy.lock"
    lock.lock_project(pin, scratch / "data")
    call = Call(**{**Call.bounded(scratch, hosts={"data.example"}).__dict__, "lock": pin})
    with pytest.raises(DataError, match="forbids a download: pet/url/- is not cached") as raised:
        fetch_url(
            "pet",
            UrlOptions(url="https://data.example/f.nc"),
            Request("pet", scratch / "data" / "pet"),
            call,
        )
    assert raised.value.code == "E210"


# -- requests, paths, answers, sidecars ----------------------------------------------------------------


def make(period="optional", kind="files", selectors=(), names=None):
    @source(
        "discharge", "hubeau", hosts=(), period=period, kind=kind, selectors=selectors, names=names
    )
    def hubeau(spec, request, call):
        return Loaded("discharge")

    return hubeau


def test_a_period_the_source_cannot_serve_is_refused(scratch):
    call = Call.local(scratch)
    start, end = datetime(2020, 1, 1), datetime(2020, 12, 31)
    with pytest.raises(DataError, match="needs a period and the request carries none") as raised:
        make(period="required")(Spec(), request(scratch), call)
    assert raised.value.code == "E207"
    with pytest.raises(DataError, match="has no time axis to cut") as raised:
        make(period="refused")(Spec(), request(scratch, start=start, end=end), call)
    assert raised.value.code == "E208"
    make(period="refused")(Spec(), request(scratch), call)
    make(period="required")(Spec(), request(scratch, start=start, end=end), call)


SELECTORS = [
    (Spec(), {}, ("extent", "stations"), "selects nothing", "E207"),
    (Spec(stations=["A"]), {"bbox": (0, 0, 1, 1)}, ("extent", "stations"), "at once", "E208"),
    (Spec(stations=["A"]), {}, ("extent",), r"does not select by \['stations'\]", "E208"),
]


@pytest.mark.parametrize(("spec", "kw", "declared", "said", "code"), SELECTORS)
def test_a_request_that_selects_wrongly_is_refused(scratch, spec, kw, declared, said, code):
    run = make(selectors=declared)
    with pytest.raises(DataError, match=said) as raised:
        run(spec, request(scratch, **kw), Call.local(scratch))
    assert raised.value.code == code


def test_a_path_outside_the_roots_of_the_call_is_refused(scratch):
    call = Call.bounded(scratch, hosts=())
    with pytest.raises(ConfigError, match="outside the allowed roots") as raised:
        make()(Spec(path=Path("/elsewhere/data.csv")), request(scratch), call)
    assert raised.value.code == "E107"
    with pytest.raises(ConfigError, match="outside the allowed roots"):
        make()(Spec(mask=Path("/elsewhere/mask.shp")), request(scratch), call)


def field_source(dataset, names=("pet",)):
    @source("pet", "sim2", hosts=(), kind="fields", names=names)
    def sim2(spec, request, call):
        return Loaded("pet", fields=(dataset,))

    return sim2


def test_a_field_the_source_did_not_declare_is_refused(scratch):
    import xarray as xr

    ds = xr.Dataset({"rain": (("x",), np.ones(2))})
    req = Request("pet", scratch / "pet", bbox=(0, 0, 1, 1), crs="EPSG:2154")
    with pytest.raises(DataError, match=r"produced \['rain'\], which its declaration") as raised:
        field_source(ds)(Spec(), req, Call.local(scratch, data_root=scratch / "data"))
    assert raised.value.code == "E209"


def test_a_field_with_no_crs_is_refused(scratch):
    import xarray as xr

    ds = xr.Dataset({"pet": (("x",), np.ones(2))})
    req = Request("pet", scratch / "data" / "pet", bbox=(0, 0, 1, 1))
    with pytest.raises(DataError, match="answered 'pet' with no CRS") as raised:
        field_source(ds)(Spec(), req, Call.local(scratch, data_root=scratch / "data"))
    assert raised.value.code == "E209" and not list((scratch / "data").rglob("*.nc"))


SIDECARS = [
    ({"source": "hubeau", "sha256": "0" * 64, "bytes": 1}, "names no variable"),
    ({"source": "hubeau", "sha256": "0" * 64, "variable": "discharge"}, "carries no bytes"),
]


@pytest.mark.parametrize(("fields", "said"), SIDECARS)
def test_a_sidecar_is_refused_at_writing(scratch, fields, said):
    target = scratch / "x.csv"
    target.write_bytes(b"x")
    with pytest.raises(DataError, match=said) as raised:
        cache.write_sidecar(target, cache.Sidecar(**fields))
    assert raised.value.code == "E202" and not (scratch / "x.csv.json").exists()


@pytest.mark.parametrize(
    ("fields", "said"),
    [
        ({"source": "hubeau", "variable": "v", "bytes": 1}, "carries no sha256 of its file"),
        (
            {"source": "hubeau", "variable": "v", "sha256": "0" * 64, "empty": True},
            "is empty, so it carries no sha256",
        ),
        (
            {"source": "hubeau", "variable": "v", "sha256": "0" * 64, "bytes": 1, "colour": "red"},
            "Extra inputs are not permitted",
        ),
    ],
)
def test_a_sidecar_that_contradicts_itself_is_refused(scratch, fields, said):
    target = scratch / "x.csv"
    target.write_bytes(b"x")
    if "Extra inputs" in said:  # extra="forbid" is checked by pydantic itself
        with pytest.raises(ValueError, match=said):
            cache.Sidecar(**fields)
        return
    known = {k: v for k, v in fields.items() if k != "colour"}
    with pytest.raises(DataError, match=said) as raised:
        cache.write_sidecar(target, cache.Sidecar(**known))
    assert raised.value.code == "E202"


def test_a_file_outside_the_data_folder_or_gone_cannot_be_recorded(scratch):
    root = scratch / "data"
    root.mkdir()
    outside = scratch / "a.csv"
    outside.write_text("x")
    with pytest.raises(DataError, match="lies outside the data folder") as raised:
        cache.record(root, outside, variable="v", source="s")
    assert raised.value.code == "E202"
    with pytest.raises(DataError, match="is not a file"):
        cache.record(root, root / "gone.csv", variable="v", source="s")


def test_a_frozen_run_refuses_a_built_map_changed_after_the_lock(scratch):
    """A cache hit of a built map is not a download: its bytes are still checked."""
    root = scratch / "data"
    tif = root / "curve_number" / "curve_number_worldcover_x.tif"
    tif.parent.mkdir(parents=True)

    @source("curve_number", "worldcover", kind="files")
    def build(spec, request, call):
        if not tif.exists():
            tif.write_bytes(b"built")
        return Loaded("curve_number", files=(tif,))

    req = Request("curve_number", tif.parent)
    build(None, req, Call.local(scratch, data_root=root))
    pin = lock.lock_project(lock.lockfile_path(scratch), root)
    frozen_one = Call(**{**Call.local(scratch, data_root=root).__dict__, "lock": pin})
    build(None, req, frozen_one)
    tif.write_bytes(b"other")
    with pytest.raises(DataError, match="SHA-256 mismatch") as raised:
        build(None, req, frozen_one)
    assert raised.value.code == "E210"


def test_lock_check_compares_the_lockfile_with_the_disk_and_writes_nothing(scratch):
    (scratch / "heights.csv").write_text("x,y,value\n1,1,1\n")
    project = small_file(scratch, TEXT + '\n[data.maps]\nheights = "heights.csv"\n')
    with pytest.raises(DataError, match="requires an existing lockfile") as raised:
        verbs.lock(str(project), check=True)
    assert raised.value.code == "E210"
    pin = Path(verbs.lock(str(project))["lock"])
    written = pin.read_bytes()
    assert verbs.lock(str(project), check=True) == {"lock": str(pin)}
    (scratch / "heights.csv").write_text("x,y,value\n1,1,2\n")
    with pytest.raises(DataError, match="sha256 maps/file heights.csv") as raised:
        verbs.lock(str(project), check=True)
    assert raised.value.code == "E210"
    other = small_file(
        scratch, TEXT + '\n[data.maps]\nheights = "heights.csv"\nmore = "more.csv"\n'
    )
    (scratch / "heights.csv").write_text("x,y,value\n1,1,1\n")
    (scratch / "more.csv").write_text("x,y,value\n1,1,1\n")
    with pytest.raises(DataError, match="unpinned maps/file more.csv"):
        verbs.lock(str(other), check=True)
    assert pin.read_bytes() == written


def test_lock_reads_the_cache_of_the_data_root(scratch):
    project = small_file(scratch / "project", TEXT)
    cache_root = scratch / "elsewhere"
    (cache_root / "discharge").mkdir(parents=True)
    record(cache_root, None, "B")
    call = Call.local(scratch / "project", data_root=cache_root)
    pin = Path(verbs.lock(str(project), call=call)["lock"])
    assert "discharge_hubeau_B_2000.csv" in pin.read_text()
    assert verbs.lock(str(project), check=True, call=call) == {"lock": str(pin)}
