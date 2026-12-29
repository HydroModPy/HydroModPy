"""Call kernels: Bounds and its refusals, host and path permission, Clock, the stop flag."""

from __future__ import annotations

import json
import os

import pytest

from hydromodpy.call import (
    STOP_SCHEMA,
    Bounds,
    Call,
    Clock,
    OutOfBounds,
    StopRequested,
    check_stop,
    host_key,
    off,
    permits_host,
    permits_path,
    request_stop,
    require_host,
    require_path,
    stop_flag_of,
)

GEO = "api.geosas.fr"
GEOPF = "data.geopf.fr"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_download_bytes": 0},
        {"max_download_bytes": -5},
        {"max_download_bytes": 1.5},
        {"max_download_bytes": True},
        {"timeout_s": 0},
        {"timeout_s": -0.5},
        {"timeout_s": "30"},
        {"seconds": 0},
        {"hosts": {""}},
        {"hosts": {"   "}},
        {"hosts": {"http://api.geosas.fr"}},
        {"hosts": {"api.geosas.fr/hydro"}},
        {"roots": ("relative/one",)},
    ],
    ids=[
        "zero-bytes",
        "negative-bytes",
        "float-bytes",
        "bool-bytes",
        "zero-delay",
        "negative-delay",
        "string-delay",
        "zero-seconds",
        "empty-host",
        "blank-host",
        "host-with-a-scheme",
        "host-with-a-path",
        "relative-root",
    ],
)
def test_bounds_refusals(kwargs):
    with pytest.raises(ValueError):
        Bounds(**kwargs)


@pytest.mark.parametrize(
    ("raw", "key"),
    [
        ("API.GeoSAS.fr", GEO),
        ("api.geosas.fr:443", GEO),
        ("  api.geosas.fr ", GEO),
        ("[::1]:8080", "::1"),
        ("[::1]", "::1"),
        ("bücher.example", "xn--bcher-kva.example"),
    ],
)
def test_host_key_rows(raw, key):
    assert host_key(raw) == key


def test_default_bounds_permit_every_host_and_path(scratch):
    bounds = Bounds()
    assert permits_host(bounds, "localhost")
    assert permits_host(bounds, "169.254.1.1")
    assert permits_path(bounds, scratch / "any")


def test_listed_host_is_permitted_whatever_its_spelling():
    bounds = Bounds(hosts=frozenset({GEO}))
    assert permits_host(bounds, "API.GEOSAS.FR")
    assert permits_host(bounds, f"{GEO}:443")
    assert not permits_host(bounds, GEOPF)


def test_empty_host_set_means_offline():
    assert not permits_host(Bounds(hosts=frozenset()), GEO)


def test_require_host_names_the_host_and_the_remedy():
    bounds = Bounds(hosts=frozenset({GEOPF}))
    with pytest.raises(OutOfBounds) as raised:
        require_host(bounds, GEO, "asking hydrometry")
    message = str(raised.value)
    assert message.startswith("asking hydrometry: the host 'api.geosas.fr' is not allowed")
    assert GEOPF in message
    assert "--allow-host" in message


def test_require_host_offline_says_so():
    with pytest.raises(OutOfBounds, match="none: this call is offline"):
        require_host(Bounds(hosts=frozenset()), GEO, "asking")


def test_permits_path_under_a_root_only(scratch):
    root = scratch / "root"
    root.mkdir()
    (scratch / "other").mkdir()
    bounds = Bounds(roots=(root,))
    assert permits_path(bounds, root)
    assert permits_path(bounds, root / "a" / "b.txt")
    assert not permits_path(bounds, scratch / "other")
    assert not permits_path(bounds, root / ".." / "other")


def test_a_link_out_of_a_root_is_refused(scratch):
    root = scratch / "root"
    root.mkdir()
    outside = scratch / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside)
    assert not permits_path(Bounds(roots=(root,)), root / "link" / "file")


def test_require_path_refusal_names_the_path_and_the_roots(scratch):
    bounds = Bounds(roots=(scratch,))
    with pytest.raises(OutOfBounds, match="the path /elsewhere is outside the allowed roots") as e:
        require_path(bounds, "/elsewhere", "reading")
    assert str(scratch.resolve()) in str(e.value)
    assert "--allow-root" in str(e.value)


def test_call_local_allows_everything(scratch):
    call = Call.local(scratch)
    assert call.root == scratch.resolve()
    assert call.data_root == call.root
    assert call.downloads == call.root / "downloads"
    assert permits_host(call.bounds, "anywhere.example")
    assert call.clock.on is False


def test_call_bounded_is_offline_and_rooted(scratch):
    data = scratch / "data"
    data.mkdir()
    call = Call.bounded(scratch / "proj", data_root=data)
    assert call.bounds.hosts == frozenset()
    assert permits_path(call.bounds, scratch / "proj" / "runs")
    assert permits_path(call.bounds, data / "dem.tif")
    assert not permits_path(call.bounds, scratch / "elsewhere")


def test_call_bounded_adds_named_hosts_and_roots(scratch):
    extra = scratch / "extra"
    extra.mkdir()
    call = Call.bounded(scratch / "proj", hosts={GEO}, roots=(extra,), seconds=60.0)
    assert permits_host(call.bounds, GEO)
    assert permits_path(call.bounds, extra / "x")
    assert call.bounds.seconds == 60.0


def test_call_is_frozen(scratch):
    with pytest.raises(AttributeError):
        Call.local(scratch).root = scratch  # type: ignore[misc]


# --- clock ---


def test_clock_spans_nest_into_paths():
    clock = Clock()
    with clock.span("run"):
        with clock.span("solve"):
            pass
        with clock.span("solve"):
            pass
    assert sorted(clock.totals) == ["run", "run/solve"]
    assert clock.totals["run/solve"][0] == 2
    assert clock.totals["run"][0] == 1
    count, total, longest = clock.totals["run/solve"]
    assert 0.0 <= longest <= total


def test_clock_span_closes_on_error():
    clock = Clock()
    with pytest.raises(RuntimeError):
        with clock.span("a"):
            raise RuntimeError
    with clock.span("b"):
        pass
    assert sorted(clock.totals) == ["a", "b"]  # "b" is not nested under the failed "a"


def test_clock_counts_sit_under_the_open_span():
    clock = Clock()
    with clock.span("solve"):
        clock.count("newton", 3)
        clock.count("newton")
    assert clock.counts == {"solve/newton": 4}


def test_clock_add_records_a_time_measured_elsewhere():
    clock = Clock()
    clock.add("listing", 6.0, n=3)
    clock.add("listing", 1.0)
    count, total, longest = clock.totals["listing"]
    assert (count, total) == (4, 7.0)
    assert longest == 2.0


def test_clock_merge_sums_totals_and_counts():
    a, b = Clock(), Clock()
    a.add("x", 1.0)
    b.add("x", 4.0)
    b.count("n", 2)
    a.merge(b)
    assert a.totals["x"] == [2, 5.0, 4.0]
    assert a.counts == {"n": 2}


def test_clock_timeline_keeps_events_only_when_asked():
    clock = Clock(timeline=True)
    with clock.span("a"):
        pass
    assert [e[0] for e in clock.events] == ["a"]
    quiet = Clock()
    with quiet.span("a"):
        pass
    assert quiet.events == []


def test_clock_off_measures_nothing():
    clock = off()
    with clock.span("a"):
        clock.count("n")
    clock.add("b", 1.0)
    assert (clock.totals, clock.counts) == ({}, {})


def test_two_clocks_do_not_share_their_spans():
    a, b = Clock(), Clock()
    with a.span("outer"):
        with b.span("inner"):
            pass
    assert list(b.totals) == ["inner"]


# --- stop flag ---


def test_no_flag_no_stop(scratch):
    check_stop(Call.local(scratch))
    check_stop(Call(root=scratch, data_root=scratch, stop_flag=scratch / ".hmp" / "stop.json"))


def test_stop_flag_path_is_inside_dot_hmp(scratch):
    assert stop_flag_of(scratch) == scratch / ".hmp" / "stop.json"


def test_request_stop_writes_the_flag_and_check_stop_reads_it(scratch):
    flag = request_stop(scratch, "2026-12-21T10:00:00Z", "node1")
    assert json.loads(flag.read_text()) == {
        "schema": STOP_SCHEMA,
        "at": "2026-12-21T10:00:00Z",
        "host": "node1",
    }
    assert not flag.with_suffix(".tmp").exists()
    call = Call(root=scratch, data_root=scratch, stop_flag=flag)
    with pytest.raises(StopRequested, match="stop requested at 2026-12-21T10:00:00Z"):
        check_stop(call)


def test_stop_requested_unwinds_like_ctrl_c():
    assert issubclass(StopRequested, KeyboardInterrupt)


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("not json", "an unreadable flag"),
        ("[1, 2]", "a flag without a date"),
        ("{}", "a flag without a date"),
    ],
)
def test_a_flag_that_cannot_be_read_still_stops(scratch, text, match):
    flag = scratch / "stop.json"
    flag.write_text(text)
    with pytest.raises(StopRequested, match=match):
        check_stop(Call(root=scratch, data_root=scratch, stop_flag=flag))
