"""Particles in a uniform flow against the closed form x(t) = x0 + K i t / n, through the library.

Compared with: the straight path of a particle in a uniform flow. A strip held at both ends
at the exact linear head has a uniform specific discharge q = K i, so a particle moves at
the pore velocity v = q / n = K i / n and Pollock's method is exact for it: x(t) = x0 + v t,
y constant. The runs go through the library: a `Model` on the strip mesh, `solve` of the
flow, `solve` of the transport beside it with `upstream=(flow,)`, and `read` into a
`MemoryStore`.

Three meshes run with MODFLOW 6 PRT: quads, jittered triangles and Voronoi polygons of a
20 m by 3 m strip. The triangles are the jittered lattice, because PRT is
wrong on a lattice of right triangles when the flow is exactly along its edges, see
`transport_helpers.jittered_triangle_strip`. The quads also run with MODPATH 6 behind MODFLOW-NWT, releasing one
particle per cell; the particles released in a fixed-head cell are left out, they sit in the
stop zone by design.

Bar: the tolerance of the reference case, a largest relative position error and transverse
drift below 1 % of the travelled distance. Measured here: 5e-15 on quads, 1.3e-3 on the
jittered triangles, 9e-5 on the Voronoi polygons with PRT, and 6e-7 with MODPATH 6.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from flow_helpers import assert_metric_below, box_grid, require_binaries
from transport_helpers import (
    SECONDS_PER_DAY,
    jittered_triangle_strip,
    read_results,
    run_flow,
    uniform_flow_strip,
)

from hydromodpy.call import Call
from hydromodpy.solvers import mf6_prt, modpath, nwt, read, solve
from hydromodpy.store import MemoryStore

STRIP_LENGTH_M = 20.0
STRIP_WIDTH_M = 3.0
SPACING_M = 1.0
WEST_HEAD_M = 3.0
EAST_HEAD_M = 2.0
AQUIFER_TOP_M = 1.5
HYDRAULIC_CONDUCTIVITY_M_PER_S = 2.0e-6
POROSITY = 0.25
STRIP_DAYS = 100.0
TRACK_TIMES_D = (20.0, 40.0)
RELEASE_X_M = 2.5

MAX_REL_ERROR = 0.01  # bar of the reference case: 1 % of the travelled distance

# Jitter of the triangle lattice, pinned so the run repeats; its p95 connection
# non-orthogonality is 40.5 deg, above the 30 deg trigger that switches XT3D on.
TRIANGLE_JITTER = 0.45
TRIANGLE_SEED = 1


def pore_velocity() -> float:
    """v = K i / n in m/s, with i = (west head - east head) / strip length."""
    gradient = (WEST_HEAD_M - EAST_HEAD_M) / STRIP_LENGTH_M
    return HYDRAULIC_CONDUCTIVITY_M_PER_S * gradient / POROSITY


def _strip_grid(kind: str):
    if kind == "jittered_triangle":
        return jittered_triangle_strip(
            STRIP_LENGTH_M, STRIP_WIDTH_M, SPACING_M, TRIANGLE_JITTER, TRIANGLE_SEED
        )
    rows = 1 if kind == "regular" else 3
    return box_grid(kind, STRIP_LENGTH_M, rows * SPACING_M, SPACING_M)


def _release_cell(grid) -> int:
    centres = np.asarray(grid.centres)
    mid_y = 0.5 * (float(centres[:, 1].min()) + float(centres[:, 1].max()))
    return int(np.argmin(np.hypot(centres[:, 0] - RELEASE_X_M, centres[:, 1] - mid_y)))


def _prt_case(kind: str, scratch: Path):
    """Run flow + PRT on the strip and return the store."""
    require_binaries("mf6")
    grid = _strip_grid(kind)
    model, _west, _east = uniform_flow_strip(
        grid,
        1,
        STRIP_DAYS * SECONDS_PER_DAY,
        1,
        HYDRAULIC_CONDUCTIVITY_M_PER_S,
        WEST_HEAD_M,
        EAST_HEAD_M,
        AQUIFER_TOP_M,
    )
    folder = scratch / f"prt_{kind}"
    folder.mkdir(parents=True, exist_ok=True)
    call = Call.local(folder)
    flow = run_flow(model, call, name="strip")
    sim = solve(
        model,
        "modflow6_prt",
        mf6_prt.Options(
            release_zone="custom",
            particle_cell_ids=[_release_cell(grid)],
            porosity=POROSITY,
            track_times=list(TRACK_TIMES_D),
            stop_time=STRIP_DAYS,
        ),
        call,
        upstream=(flow,),
    )
    store = read_results(flow, sim)
    return store, grid


@pytest.mark.validation
@pytest.mark.analytical
@pytest.mark.transient
@pytest.mark.mf6
@pytest.mark.fast
@pytest.mark.parametrize("kind", ["regular", "jittered_triangle", "voronoi"])
def test_prt_uniform_velocity_streamline(kind: str, scratch: Path):
    """One particle tracked by PRT against x0 + v t, on quads, jittered triangles and Voronoi."""
    store, grid = _prt_case(kind, scratch)
    x = store.fields["particle_x"]
    y = store.fields["particle_y"]
    t = store.fields["particle_time"]
    status = store.fields["particle_status"]
    v = pore_velocity()
    moving = np.isfinite(t[0]) & (t[0] > 0.0) & (status[0] == 1.0)
    travelled = v * t[0, moving] * SECONDS_PER_DAY  # m
    x_error = np.abs(x[0, moving] - (x[0, 0] + travelled)) / travelled
    y_drift = np.abs(y[0, moving] - y[0, 0]) / travelled
    assert_metric_below(
        f"Largest relative position error along the PRT track on {kind}",
        float(x_error.max()),
        MAX_REL_ERROR,
    )
    assert_metric_below(
        f"Largest relative transverse drift of the PRT particle on {kind}",
        float(y_drift.max()),
        MAX_REL_ERROR,
    )


@pytest.mark.validation
@pytest.mark.analytical
@pytest.mark.transient
@pytest.mark.nwt
@pytest.mark.fast
def test_modpath_uniform_velocity_streamline_on_quads(scratch: Path):
    """Every interior particle tracked by MODPATH 6 behind MODFLOW-NWT against x0 + v t."""
    require_binaries("mfnwt", "mp6")
    nper, perlen_s = 10, 10.0 * SECONDS_PER_DAY  # one pathline record per period
    grid = box_grid("regular", STRIP_LENGTH_M, SPACING_M, SPACING_M)
    model, west, east = uniform_flow_strip(
        grid,
        nper,
        perlen_s,
        1,
        HYDRAULIC_CONDUCTIVITY_M_PER_S,
        WEST_HEAD_M,
        EAST_HEAD_M,
        AQUIFER_TOP_M,
    )
    folder = scratch / "modpath"
    folder.mkdir(parents=True, exist_ok=True)
    call = Call.local(folder)
    flow = solve(
        model,
        "modflow_nwt",
        nwt.Options(
            name="strip",
            runtime=nwt.Runtime(nwt=nwt.NwtOptions(headtol=1e-7, fluxtol=1e-9)),
        ),
        call,
    )
    sim = solve(
        model,
        "modpath",
        modpath.Options(zone_partic="domain", track_dir="forward", porosity=POROSITY),
        call,
        upstream=(flow,),
    )
    store = MemoryStore(precision="exact")
    read(sim, store)
    x = store.fields["particle_x"]
    y = store.fields["particle_y"]
    t = store.fields["particle_time"]
    v = pore_velocity()
    centres = np.asarray(grid.centres)
    held = set(np.asarray(west).tolist()) | set(np.asarray(east).tolist())
    x_errors, y_drifts = [], []
    for p in range(x.shape[0]):
        release = int(np.argmin(np.hypot(centres[:, 0] - x[p, 0], centres[:, 1] - y[p, 0])))
        if release in held:
            continue  # released in a fixed-head cell: the stop zone owns it
        moving = np.isfinite(t[p]) & (t[p] > 0.0)
        if not moving.any():
            continue
        travelled = v * t[p, moving] * SECONDS_PER_DAY
        x_errors.append(float(np.max(np.abs(x[p, moving] - (x[p, 0] + travelled)) / travelled)))
        y_drifts.append(float(np.max(np.abs(y[p, moving] - y[p, 0]) / travelled)))
    assert x_errors, "no interior particle was tracked"
    assert_metric_below(
        "Largest relative position error along the MODPATH tracks", max(x_errors), MAX_REL_ERROR
    )
    assert_metric_below(
        "Largest relative transverse drift of the MODPATH particles", max(y_drifts), MAX_REL_ERROR
    )
