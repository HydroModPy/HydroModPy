"""The MODFLOW 6 build: names, refusals, the boundary dict and the packages it writes.

A small 3x3 model is built in memory, written, and read back with flopy, so the WEL, HFB
and EVT files the build writes are the ones MODFLOW 6 reads. A new boundary kind enters
by one entry of `BOUNDARY_PACKAGES` on a copy of the dict, as a GHB here.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.grid import Grid
from hydromodpy.model import Model
from hydromodpy.model.barriers import Barrier
from hydromodpy.model.boundaries import Drain, FixedHead
from hydromodpy.model.column import Column
from hydromodpy.model.initial import HeadRule
from hydromodpy.model.recharge import Evaporation
from hydromodpy.model.wells import Well
from hydromodpy.solvers import mf6
from hydromodpy.time import TimeAxis


def grid_3x3() -> Grid:
    """A 3x3 regular grid of 10 m cells, row 0 north."""
    xs = [0.0, 10.0, 20.0, 30.0]
    ys = [0.0, 10.0, 20.0, 30.0]
    vertices = np.array([(x, y) for y in ys for x in xs], dtype=float)
    cells = np.array(
        [
            [r * 4 + c, r * 4 + c + 1, (r + 1) * 4 + c + 1, (r + 1) * 4 + c]
            for r in range(3)
            for c in range(3)
        ],
        dtype=np.int64,
    )
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(3, 3),
        crs="EPSG:2154",
    )


def one_period() -> TimeAxis:
    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    return TimeAxis(
        start=t0,
        ends=np.array([t0 + np.timedelta64(1, "D")], dtype="datetime64[s]"),
        steady=np.array([False]),
        nstp=np.ones(1, dtype=np.int64),
        tsmult=np.ones(1),
    )


def small_model(**kwargs) -> Model:
    """A Model on the 3x3 grid, one layer of 5 m under a 10 m ground."""
    grid = grid_3x3()
    n = grid.n_cells
    column = Column(
        ground=np.full(n, 10.0),
        top=np.full(n, 10.0),
        botm=np.full((1, n), 5.0),
        idomain=np.ones((1, n), dtype=np.int32),
    )
    base = dict(
        grid=grid,
        column=column,
        ground=np.full(n, 10.0),
        K=np.full((1, n), 1e-4),
        K33=None,
        Sy=np.full((1, n), 0.15),
        Ss=np.full((1, n), 1e-5),
        time=one_period(),
        recharge=np.full((1, n), 1.0e-8),
        initial=HeadRule("top"),
    )
    base.update(kwargs)
    return Model(**base)


def options(name: str = "build_test") -> mf6.Options:
    return mf6.Options(name=name)


def test_safe_name_stays_short_and_hashes_the_long_ones():
    assert mf6.safe_name("demo mf6") == "demo_mf6"
    assert mf6.safe_name("Demo_MF6") == "demo_mf6"
    long = "a_very_long_model_name_for_modflow"
    out = mf6.safe_name(long)
    assert len(out) == 16 and out != long
    assert mf6.safe_name(long) == out  # the hash is stable
    assert mf6.safe_name("x" * 40, max_len=6) == "xxxxxx"


def test_a_catchment_mesh_of_one_cell_is_refused_before_writing(scratch):
    grid = grid_3x3()
    one = Grid(
        vertices=grid.vertices,
        cells=grid.cells[:1],
        centres=grid.centres[:1],
        engine="catchment",
        crs="EPSG:2154",
    )
    model = small_model(
        grid=one,
        column=dataclasses.replace(
            small_model().column, botm=np.full((1, 1), 5.0), idomain=np.ones((1, 1), dtype=np.int32)
        ),
        ground=np.full(1, 10.0),
        K=np.full((1, 1), 1e-4),
        Sy=np.full((1, 1), 0.15),
        Ss=np.full((1, 1), 1e-5),
        recharge=np.full((1, 1), 1.0e-8),
    )
    model = dataclasses.replace(
        model,
        column=Column(
            ground=np.full(1, 10.0),
            top=np.full(1, 10.0),
            botm=np.full((1, 1), 5.0),
            idomain=np.ones((1, 1), dtype=np.int32),
        ),
    )
    call = Call.local(scratch)
    with pytest.raises(SolverError) as caught:
        mf6.build(model, options(), call)
    assert caught.value.code == "E407"
    assert "catchment" in str(caught.value)
    assert not list(scratch.rglob("*.disv"))  # refused before writing


def test_a_windows_path_too_long_for_mf6_is_refused(scratch):
    deep = scratch
    for _ in range(4):
        deep = deep / ("d" * 60)
    model = small_model()
    call = Call.local(deep)
    sim = mf6.build(model, options(), call)
    assert (sim.folder / "build_test.disv").is_file()
    with pytest.raises(SolverError) as caught:
        mf6.refuse_long_paths(sim.native["flopy"], windows=True)
    assert caught.value.code == "E406"
    assert "shorter folder" in str(caught.value)
    mf6.refuse_long_paths(sim.native["flopy"])  # the host is Linux: nothing refused
    short = mf6.build(small_model(), options(), Call.local(scratch))
    mf6.refuse_long_paths(short.native["flopy"], windows=True)  # under the limit: fine


def test_a_build_writes_wel_hfb_and_evt_and_flopy_reads_them_back(scratch):
    n = 9
    well = Well(name="w0", layer=0, cell=4, rate=np.array([-1.0e-4]))
    barrier = Barrier(
        name="b0",
        cell_a=np.array([0], dtype=np.int64),
        cell_b=np.array([1], dtype=np.int64),
        layer=np.array([0], dtype=np.int64),
        hydchr=np.array([1.0e-9]),
    )
    evaporation = Evaporation(rate=np.full((1, n), 2.0e-8), surface=np.full(n, 10.0), depth=1.0)
    model = small_model(wells=(well,), barriers=(barrier,), evaporation=evaporation)
    call = Call.local(scratch)
    sim = mf6.build(model, options(), call)
    assert sim.native["flopy"] is not None and sim.native["gwf"] is not None
    assert (sim.folder / "build_test.disv").is_file()
    assert (sim.folder / "build_test.ground.npz").is_file()
    assert (sim.folder / "build_test.flow_properties.npz").is_file()

    import flopy

    fs = flopy.mf6.MFSimulation.load(sim_ws=str(sim.folder), verbosity_level=0)
    gwf = fs.get_model()
    packages = {p.package_type: p for p in gwf.packagelist}
    wel = packages["wel"].stress_period_data.get_data()
    assert wel[0]["q"].tolist() == [-1.0e-4]
    assert wel[0]["cellid"].tolist() == [(0, 4)]
    assert packages["wel"].auto_flow_reduce.get_data() == pytest.approx(0.1)
    hfb = packages["hfb"].stress_period_data.get_data()
    assert hfb[0]["hydchr"].tolist() == [1.0e-9]
    assert [list(map(int, row)) for row in hfb[0]["cellid1"]] == [[0, 0]]
    assert [list(map(int, row)) for row in hfb[0]["cellid2"]] == [[0, 1]]
    evta = packages["evta"]
    np.testing.assert_array_equal(evta.rate.get_data()[0], np.full(n, 2.0e-8))
    np.testing.assert_array_equal(evta.surface.get_data()[0], np.full(n, 10.0))
    depth = evta.depth.get_data()
    depth = depth[0] if isinstance(depth, dict) else depth
    assert float(np.asarray(depth).ravel()[0]) == 1.0


@dataclass(frozen=True)
class GeneralHead:
    """A GHB row of a test: one head and one conductance per cell, per period."""

    name: str
    layers: np.ndarray
    cells: np.ndarray
    head: np.ndarray  # (nper, n) m
    conductance: np.ndarray  # (n,) m2/s


def write_general_heads(gwf, model, rows) -> None:
    """The GHB package of the test rows, one block per period."""
    import flopy

    nper = int(np.atleast_2d(np.asarray(rows[0].head, dtype=float)).shape[0])
    spd = {
        kper: [
            [
                int(r.layers[i]),
                int(r.cells[i]),
                float(np.asarray(r.head, dtype=float)[kper, i]),
                float(r.conductance[i]),
            ]
            for r in rows
            for i in range(r.cells.size)
        ]
        for kper in range(nper)
    }
    flopy.mf6.ModflowGwfghb(gwf, stress_period_data=spd, save_flows=True)


def test_a_new_boundary_kind_enters_by_one_row_of_the_dict(scratch):
    ghb = GeneralHead(
        name="ghb",
        layers=np.array([0, 0], dtype=np.int64),
        cells=np.array([0, 2], dtype=np.int64),
        head=np.array([[8.0, 7.0]]),
        conductance=np.array([1.0e-4, 2.0e-4]),
    )
    model = small_model(boundaries=(ghb,))
    packages = dict(mf6.BOUNDARY_PACKAGES)
    packages[GeneralHead] = write_general_heads
    call = Call.local(scratch)
    sim = mf6.build(model, options(), call, packages=packages)

    import flopy

    fs = flopy.mf6.MFSimulation.load(sim_ws=str(sim.folder), verbosity_level=0)
    gwf = fs.get_model()
    ghb_package = next(p for p in gwf.packagelist if p.package_type == "ghb")
    data = ghb_package.stress_period_data.get_data()
    rows = sorted((int(r["cellid"][1]), float(r["bhead"]), float(r["cond"])) for r in data[0])
    assert rows == [(0, 8.0, 1.0e-4), (2, 7.0, 2.0e-4)]


def test_the_fixed_heads_and_the_drain_still_write_through_the_dict(scratch):
    head = FixedHead(
        "west_side",
        "west",
        np.array([0], dtype=np.int64),
        np.array([0], dtype=np.int64),
        np.array([[9.0]]),
    )
    drain = Drain(
        layers=np.array([0], dtype=np.int64),
        cells=np.array([8], dtype=np.int64),
        elevation=np.array([9.5]),
        conductance=np.array([1.0e-3]),
    )
    model = small_model(boundaries=(head, drain))
    sim = mf6.build(model, options(), Call.local(scratch))
    import flopy

    fs = flopy.mf6.MFSimulation.load(sim_ws=str(sim.folder), verbosity_level=0)
    types = {p.package_type for p in fs.get_model().packagelist}
    assert {"chd", "drn"} <= types


def test_externalize_periods_keeps_short_records_internal():
    """Below 64 array periods the payload stays INTERNAL; a uniform period is CONSTANT."""
    spd = {0: 1.0e-8, 1: np.arange(9.0) * 1e-9}
    assert mf6.externalize_periods(spd, basename="m", package="rcha") is spd
    rows = np.stack([np.arange(9.0) * (k + 1) * 1e-9 for k in range(63)])
    spd = {k: rows[k] for k in range(63)}
    spd[63] = 2.0e-8
    out = mf6.externalize_periods(spd, basename="m", package="rcha")
    assert out is spd  # 63 array periods: still INTERNAL


def test_externalize_periods_sends_64_arrays_to_binary():
    """From 64 array periods each goes to `m.<package>.<kper>.bin` (BINARY) with factor 1.0."""
    rows = np.stack([np.arange(9.0) * (k + 1) * 1e-9 for k in range(64)])
    spd = {k: rows[k] for k in range(64)}
    spd[64] = 2.0e-8  # one CONSTANT period among the arrays
    out = mf6.externalize_periods(spd, basename="m", package="evta")
    assert out[64] == 2.0e-8
    for k in range(64):
        assert out[k]["factor"] == 1.0 and out[k]["binary"] is True
        assert out[k]["filename"] == f"m.evta.{k}.bin"
        assert np.array_equal(out[k]["data"], rows[k])


def long_record_model(nper: int) -> Model:
    """A 3x3 model whose recharge differs on every cell of every period."""
    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    time = TimeAxis(
        start=t0,
        ends=(t0 + np.arange(1, nper + 1).astype("timedelta64[D]")).astype("datetime64[s]"),
        steady=np.zeros(nper, dtype=bool),
        nstp=np.ones(nper, dtype=np.int64),
        tsmult=np.ones(nper),
    )
    rates = (
        np.full((nper, 9), 1.0e-8) * (1.0 + np.arange(nper)[:, None] / 1000.0)
        + np.arange(9)[None, :] * 1.0e-12
    )
    return small_model(time=time, recharge=rates)


def test_a_long_recharge_record_is_written_as_open_close_binary(scratch):
    """A 70-period record writes OPEN/CLOSE .rcha.<kper>.bin (BINARY) files whose doubles
    flopy reads back exactly; a 10-period record stays INTERNAL (v2 externalize_recharge_spd)."""
    import flopy

    nper = 70
    model = long_record_model(nper)
    sim = mf6.build(model, options(), Call.local(scratch))
    text = (sim.folder / "build_test.rcha").read_text()
    assert text.count("OPEN/CLOSE") == nper
    assert "CONSTANT" not in text  # no uniform period in this record
    for k in (0, nper // 2, nper - 1):
        assert (sim.folder / f"build_test.rcha.{k}.bin").is_file()
    fs = flopy.mf6.MFSimulation.load(sim_ws=str(sim.folder), verbosity_level=0)
    data = fs.get_model().rcha.recharge.get_data()
    for k in range(nper):
        assert np.array_equal(np.asarray(data[k]).reshape(9), model.recharge[k])

    short = mf6.build(long_record_model(10), options("short"), Call.local(scratch / "short"))
    text = (short.folder / "short.rcha").read_text()
    assert "OPEN/CLOSE" not in text and not list(short.folder.glob("short.rcha.*.bin"))
