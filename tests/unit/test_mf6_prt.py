"""Particle tracking by MODFLOW 6 PRT: the physics and the release rules, on small models.

`prt_tracks` runs the flow of a `small_model` and then the transport on it, and gives the
stored fields. The strip tests use a confined 1D aquifer (heads above the top, so the
thickness is exactly the cell height and the flow is uniform), where a particle moves at
v = K i / n exactly, Pollock's method being exact in a uniform field.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.model.initial import HeadRule
from hydromodpy.solvers import read, solve
from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.solvers.modflow6 import particles as mf6_prt
from hydromodpy.solvers.modflow6 import release
from hydromodpy.store import MemoryStore
from tests.unit.test_mf6_build import built, drain, fixed_head, small_model, time_axis

K = 1.0e-4  # m/s, the K of small_model
N = 0.25  # porosity of the tests


def prt_tracks(model, options: dict, scratch: Path, **runtime) -> tuple[MemoryStore, object]:
    """Run the flow of `model`, then the PRT transport, and return the store and its Sim."""
    call = Call.local(scratch)
    flow = mf6.run(built(model, scratch, **runtime))
    sim = solve(model, mf6_prt, mf6_prt.Options.model_validate(options), call, upstream=(flow,))
    store = MemoryStore()
    read(sim, store)
    return store, sim


def uniform_strip(ncol=40, days=40.0, **changes) -> object:
    """A confined 1D strip, heads 12 west and 11 east over the cell centres: i = 1 / (10 (ncol - 1))."""
    model = small_model(
        nrow=1,
        ncol=ncol,
        recharge=0.0,
        time=time_axis((days,), steady=True),
        boundaries=(
            fixed_head([0], 12.0, name="west_side", where="west"),
            fixed_head([ncol - 1], 11.0, name="east_side", where="east"),
        ),
        initial=HeadRule("custom", 11.5),
        **changes,
    )
    return model


def _track_arrays(store: MemoryStore) -> dict[str, np.ndarray]:
    """Pivot `particle_tracks` into `(n_particles, max_steps)` arrays (times in days)."""
    df = store.tables["particle_tracks"]
    pids = sorted(df["particle"].unique())
    n_p = len(pids)
    max_s = int(df["step"].max()) + 1 if len(df) else 0
    pid_to_i = {p: i for i, p in enumerate(pids)}
    out = {k: np.full((n_p, max_s), np.nan, dtype=float) for k in ("x", "y", "z", "time", "status")}
    rows_i = df["particle"].map(pid_to_i).to_numpy(dtype=int)
    cols_i = df["step"].to_numpy(dtype=int)
    for col in ("x", "y", "z", "status"):
        out[col][rows_i, cols_i] = df[col].to_numpy(dtype=float)
    out["time"][rows_i, cols_i] = df["time"].to_numpy(dtype=float) / 86400.0
    return out


def test_a_particle_moves_at_k_i_over_n_in_a_uniform_flow(scratch):
    ncol = 40
    store, _ = prt_tracks(
        uniform_strip(ncol),
        {
            "release": "custom",
            "cells": [10],
            "porosity": N,
            "track_times": ["4 days", "8 days", "12 days", "20 days", "30 days"],
        },
        scratch,
    )
    arr = _track_arrays(store)
    x, t, z = arr["x"], arr["time"], arr["z"]
    assert x.shape[0] == 1
    assert t[0, :6].tolist() == [0.0, 4.0, 8.0, 12.0, 20.0, 30.0]  # release then the user times
    i = 1.0 / (10.0 * (ncol - 1))  # the head drop of 1 m over the centres of the end cells
    v = K * i / N
    expected = 105.0 + v * t[0, :6] * 86400.0
    assert np.max(np.abs(x[0, :6] - expected)) < 1.0e-4  # m, Pollock is exact here
    finite = np.isfinite(t[0])
    assert np.all(z[0, finite] == z[0, 0])  # no vertical drift in a 1D flow


def test_two_particles_never_cross(scratch):
    store, _ = prt_tracks(
        uniform_strip(),
        {
            "release": "custom",
            "cells": [10, 11],
            "porosity": N,
            "track_times": ["4 days", "12 days", "30 days"],
        },
        scratch,
    )
    arr = _track_arrays(store)
    x, t = arr["x"], arr["time"]
    assert x.shape[0] == 2
    # on the way (the user times), the second particle stays one cell ahead of the first
    on_way = np.isin(t[0], [0.0, 4.0, 12.0, 30.0])
    assert (x[1, on_way] > x[0, on_way]).all()
    assert np.max(np.abs((x[1, on_way] - x[0, on_way]) - 10.0)) < 1.0e-4
    # both stop at the face of the fixed-head cell, so the gap closes only at the end
    both = np.isfinite(x).all(axis=0)
    assert (x[1, both] >= x[0, both]).all()


def test_the_residence_time_to_a_drain_follows_the_closed_form(scratch):
    """t = n H / R ln(L / x), Dupuit with a constant thickness, uniform recharge, a divide at x = 0.

    The head stays above the top of the 10 m aquifer, so the cell is confined and its
    thickness is exactly H = 10 m; the drain sits in the last cell, whose side is at
    x = 390 m, so L = 390 m there. In that cell the particle rises to the top face, where the
    drain takes its water. The mesh integrates the log cell by cell, which
    costs about 1e-6 relative at dx = 10 m and x = 205 m; the tolerance is 1e-3.
    """
    ncol, days = 40, 2000.0
    R = 1.0e-8  # m/s, the uniform recharge
    model = small_model(
        nrow=1,
        ncol=ncol,
        recharge=R,
        time=time_axis((days,), steady=True),
        boundaries=(drain([ncol - 1], 10.0, 1.0e-2),),
        initial=HeadRule("custom", 10.5),
    )
    store, _ = prt_tracks(model, {"release": "custom", "cells": [20], "porosity": N}, scratch)
    arr = _track_arrays(store)
    x, t, status = arr["x"], arr["time"], arr["status"]
    last = int(np.sum(np.isfinite(t[0])) - 1)
    assert status[0, last] == 2.0  # at a face of the boundary, the top of the drain cell
    assert arr["z"][0, last] == pytest.approx(10.0, abs=1.0e-6)
    enters = int(np.flatnonzero(np.abs(x[0] - 390.0) < 1.0e-6)[0])
    travel = t[0, enters] - t[0, 0]  # days
    closed = N * 10.0 / R * np.log(390.0 / 205.0) / 86400.0  # days
    assert abs(travel - closed) / closed < 1.0e-3


@pytest.mark.parametrize("ncol", [40, 80])
def test_the_mean_travel_time_to_a_seepage_face_is_the_volume_over_the_flow(ncol, scratch):
    """Mean age = n V / Q = n H / R, one particle per cell entering with a uniform recharge.

    Drains cover the lower half of the hillslope and each takes a part of the water that
    passes under it. The heads stay above the top of the 10 m aquifer, so V = H L exactly.
    One particle per cell samples the ages, which costs 1 to 2 % here; the tolerance is 3 %.
    With the drains spread inside their cells the mean is 3.3 and 5.4 times this value.
    """
    R = 1.0e-8  # m/s
    model = small_model(
        ncol=ncol,
        nlay=4,
        recharge=R,
        time=time_axis((10.0,), steady=True),
        boundaries=(drain(np.arange(ncol // 2, ncol), 10.0, 2.0e-6),),
        initial=HeadRule("custom", 12.0),
    )
    closure = {"outer_dvclose": 1.0e-6, "inner_dvclose": 1.0e-7}
    store, _ = prt_tracks(model, {"porosity": N, "local_z": 1.0}, scratch, **closure)
    tracks = store.tables["particle_tracks"].groupby("particle")
    age = tracks["time"].max() - tracks["time"].min()  # s
    assert age.size == ncol
    assert age.mean() == pytest.approx(N * 10.0 / R, rel=0.03)


def test_the_default_release_is_once_at_time_zero(scratch):
    store, _ = prt_tracks(
        uniform_strip(),
        {"release": "custom", "cells": [10], "porosity": N},
        scratch,
    )
    t = _track_arrays(store)["time"]
    assert t.shape[0] == 1  # one release point, one release time
    assert t[0, 0] == 0.0


def test_release_times_release_again_at_each_time(scratch):
    store, _ = prt_tracks(
        uniform_strip(),
        {
            "release": "custom",
            "cells": [10],
            "porosity": N,
            "release_times": ["0 days", "10 days"],
            "track_times": ["10 days", "20 days", "30 days"],
        },
        scratch,
    )
    arr = _track_arrays(store)
    x, t = arr["x"], arr["time"]
    assert x.shape[0] == 2  # the same point released twice
    assert t[1, 0] == pytest.approx(10.0, abs=1.0e-7) and x[1, 0] == 105.0
    assert t[0, 0] == 0.0
    i = 1.0 / (10.0 * 39)
    v = K * i / N
    # at t = 30 d the first particle has traveled 30 d, the second only 20 d
    col = int(np.flatnonzero(t[0] == 30.0)[0])
    assert abs(x[0, col] - (105.0 + v * 30.0 * 86400.0)) < 1.0e-4
    col1 = int(np.flatnonzero(t[1] == 30.0)[0])
    assert abs(x[1, col1] - (105.0 + v * 20.0 * 86400.0)) < 1.0e-4


@pytest.mark.parametrize("nstp", [1, 7])
@pytest.mark.parametrize("releases", [[0.0, 10.0, 31.0], [31.0, 40.0], [59.0, 31.0, 31.0]])
def test_a_release_on_the_start_of_a_step_makes_one_clean_track(releases, nstp, scratch):
    """MODFLOW 6 takes a time between two steps in both, and would release the particle twice."""
    months = (31.0, 28.0, 31.0)
    time = dataclasses.replace(time_axis(months, steady=True), nstp=np.full(3, nstp))
    model = dataclasses.replace(uniform_strip(), time=time, recharge=np.zeros((3, 40)))
    options = {"release": "custom", "cells": [10], "porosity": N}
    store, _ = prt_tracks(
        model, {**options, "release_times": [f"{r} days" for r in releases]}, scratch
    )
    arr = _track_arrays(store)
    x, t = arr["x"], arr["time"]
    np.testing.assert_allclose(t[:, 0], sorted(set(releases)), atol=1.0e-7)
    v = K / (10.0 * 39) / N * 86400.0  # m/d
    for path, times in zip(x, t, strict=True):
        moving = np.isfinite(times)
        assert (np.diff(times[moving]) >= 0.0).all()
        until_exit = times[moving][:-1]
        expected = 105.0 + v * (until_exit - until_exit[0])
        np.testing.assert_allclose(path[moving][:-1], expected, atol=2.0e-4)


def test_tracks_of_different_lengths_are_padded_with_nan(scratch):
    store, _ = prt_tracks(
        uniform_strip(),
        {
            "release": "custom",
            "cells": [10, 11],
            "porosity": N,
        },
        scratch,
    )
    arr = _track_arrays(store)
    x, t = arr["x"], arr["time"]
    counts = np.sum(np.isfinite(t), axis=1)
    assert counts[0] != counts[1]  # one particle reaches the fixed head before the other
    assert np.isnan(x[0, counts[0] :]).all() and np.isnan(x[1, counts[1] :]).all()
    assert np.isfinite(x[0, : counts[0]]).all()


def test_the_results_do_not_depend_on_which_track_file_is_written(scratch):
    options = {"release": "custom", "cells": [10], "porosity": N}
    binary, _ = prt_tracks(uniform_strip(), options | {"write_track_binary": True}, scratch / "bin")
    csv, _ = prt_tracks(uniform_strip(), options | {"write_track_binary": False}, scratch / "csv")
    b_arr, c_arr = _track_arrays(binary), _track_arrays(csv)
    for name in ("x", "y", "z", "time"):
        a, b = b_arr[name], c_arr[name]
        assert a.shape == b.shape
        assert np.allclose(a, b, rtol=0, atol=1.0e-9, equal_nan=True)


# --- the release zones, read on the Model alone ----------------------------------------------


def zoned_model():
    """A 4 x 5 mesh with the ground rising from 0 to 19, and a stream head on cells 3 and 8."""
    model = small_model(nrow=4, ncol=5)
    ground = np.arange(20, dtype=float)
    column = dataclasses.replace(model.column, ground=ground, top=ground)
    model = dataclasses.replace(model, column=column, ground=ground)
    stream = fixed_head([3, 8], 5.0, name="stream", where="top")
    return dataclasses.replace(model, boundaries=(stream,))


def cells_of(zone: str, **extra) -> set[int]:
    options = mf6_prt.Options.model_validate({"release": zone, **extra})
    return set(
        release.release_cells(
            zoned_model(),
            options.release,
            cells=options.cells,
            upstream_top_quantile=options.upstream_top_quantile,
            outlet_bottom_quantile=options.outlet_bottom_quantile,
            every=options.every,
            max_particles=options.max_particles,
        ).tolist()
    )


def test_each_release_zone_gives_the_cells_its_name_says():
    assert cells_of("domain") == set(range(20))
    assert cells_of("river") == {3, 8}
    assert cells_of("domain_nonriver") == set(range(20)) - {3, 8}
    assert cells_of("upstream") == {18, 19}  # the top decile of the grounds 0..19
    assert cells_of("upstream_nonriver") == {18, 19}
    assert cells_of("upstream", upstream_top_quantile=0.5) == set(range(10, 20))
    assert cells_of("outlet") == {3}  # the lowest decile of the river cells 3 and 8
    assert cells_of("outlet", outlet_bottom_quantile=1.0) == {3, 8}
    assert cells_of("custom", cells=[7, 5]) == {5, 7}


def test_sel_slice_keeps_one_cell_out_of_many_in_cell_order():
    assert cells_of("domain", every=2) == set(range(0, 20, 2))


def test_max_particles_spreads_over_the_zone_instead_of_taking_the_first_cells():
    kept = cells_of("domain", max_particles=3)
    assert len(kept) == 3
    assert kept != {0, 1, 2}
    centres = np.asarray(zoned_model().grid.centres, dtype=float)[sorted(kept)]
    gaps = np.sqrt(((centres[:, None, :] - centres[None, :, :]) ** 2).sum(axis=2))
    assert gaps[gaps > 0].min() > 25.0  # m, the farthest-point walk covers the zone
    assert len(cells_of("domain", max_particles=100)) == 20  # no cut below the zone size


def test_the_release_points_sit_at_the_cell_centres_in_the_top_active_layer():
    model = zoned_model()
    idomain = np.ones((1, 20), dtype=np.int32)
    idomain[0, 5] = 0  # an inactive column releases nothing
    model = dataclasses.replace(model, column=dataclasses.replace(model.column, idomain=idomain))
    options = mf6_prt.Options.model_validate({"release": "custom", "cells": [0, 5, 19]})
    with pytest.raises(SolverError) as caught:
        release.release_cells(model, options.release, cells=options.cells)  # cell 5 is inactive
    assert caught.value.code == "E405"
    rows = release.packagedata(
        model,
        release.release_cells(model, "domain"),
        0.5,
    )
    assert len(rows) == 19
    first = rows[0]
    assert (
        first[1] == (0, 0) and first[2:4] == (5.0, 35.0) and first[4] == 0.5 and first[5] == "prt_0"
    )  # row 0 is the north-west cell of the 4 x 5 grid
    assert rows[-1][1] == (0, 19)


def test_regular_track_times_run_from_zero_to_stop_time():
    times = release.track_times_s(None, 10.0 * 86400.0, 25.0 * 86400.0)
    assert [round(value / 86400.0, 12) for value in times] == [0.0, 10.0, 20.0, 25.0]
    assert [
        value / 86400.0 for value in release.track_times_s([86400.0, 3.0 * 86400.0], None, None)
    ] == [
        1.0,
        3.0,
    ]
    assert release.track_times_s(None, None, None) is None
