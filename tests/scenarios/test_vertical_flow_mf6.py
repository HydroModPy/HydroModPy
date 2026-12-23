"""The vertical flow of MODFLOW 6 on a first layer of varying thickness, against the hand value.

Under a recharge R = dh / (b1 / (2 Kv) + b2 / (2 Kv)) on each cell, with the second layer held at
one head, the first one stands dh above it everywhere and nothing flows sideways. The top that
MODFLOW 6 reads is raised, which must not change this difference.
"""

from __future__ import annotations

import dataclasses

import numpy as np
import pytest

from hydromodpy.call import Call
from hydromodpy.grid import Grid
from hydromodpy.model import Model
from hydromodpy.model.column import Column
from hydromodpy.model.initial import HeadRule
from hydromodpy.solvers import solve
from hydromodpy.solvers.modflow6 import flow as mf6
from tests.unit.test_mf6_build import fixed_head, time_axis
from validation_cases.meshes import box_grid

KV = 1.0e-7  # m/s
RISE = 0.5  # m, the head of layer 1 over the one of layer 2
TIGHT = {"outer_dvclose": 1e-5, "inner_dvclose": 1e-7, "inner_rclose": 1e-9}
CLOSURE_M = 5.0e-4
"""What the stop of the solver leaves on the rise. It falls ten times with a stop ten times
tighter, and the raised top alone gave an error of 0.06 m."""


def two_layers(grid: Grid, kv: float = KV, **changes) -> Model:
    """A first layer of 10 to 15 m over one of 5 m, held at 14 m, under the recharge of `RISE`."""
    n = grid.n_cells
    top = np.full(n, 20.0)
    first = 10.0 - 5.0 * grid.centres[:, 0] / 60.0
    column = Column(
        ground=top, top=top, botm=np.array([first, first - 5.0]), idomain=np.ones((2, n), int)
    )
    resistance = (top - first) / (2.0 * KV) + 5.0 / (2.0 * KV)
    model = Model(
        grid=grid,
        column=column,
        ground=top,
        K=np.full((2, n), 1.0e-4),
        K33=np.full((2, n), kv),
        Sy=np.full((2, n), 0.1),
        Ss=np.full((2, n), 1.0e-5),
        time=time_axis(steady=True),
        recharge=(RISE / resistance)[None],
        initial=HeadRule("custom", 14.0),
        boundaries=(fixed_head(np.arange(n), np.full(n, 14.0), layer=1),),
    )
    return dataclasses.replace(model, **changes)


def rise(sim) -> np.ndarray:
    head = sim.native["heads"][-1]
    return head[0] - head[1]


@pytest.mark.parametrize("xt3d", [False, True])
@pytest.mark.parametrize("engine", ["regular", "triangle", "voronoi"])
def test_the_raised_top_leaves_the_vertical_resistance(engine, xt3d, scratch):
    model = two_layers(box_grid(engine, 60.0, 20.0, 10.0))
    sim = solve(model, "modflow6", mf6.Options(xt3d=xt3d, **TIGHT), Call.local(scratch))
    np.testing.assert_allclose(rise(sim), RISE, atol=CLOSURE_M)


def test_a_tensor_turned_in_the_plane_keeps_the_vertical_resistance(scratch):
    grid = box_grid("regular", 60.0, 20.0, 10.0)
    shape = (2, grid.n_cells)
    turned = {"K22": np.full(shape, 1e-5), "angles": {"angle1": np.full(shape, 30.0)}}
    sim = solve(two_layers(grid, **turned), "modflow6", mf6.Options(**TIGHT), Call.local(scratch))
    np.testing.assert_allclose(rise(sim), RISE, atol=CLOSURE_M)


def test_a_rerun_with_another_vertical_conductivity_keeps_the_real_thickness(scratch):
    grid, options, call = (
        box_grid("regular", 60.0, 20.0, 10.0),
        mf6.Options(**TIGHT),
        Call.local(scratch),
    )
    first = solve(two_layers(grid), "modflow6", options, call)
    again = solve(two_layers(grid, kv=2.0 * KV), "modflow6", options, call, previous=first)
    assert first.native["spent"]
    np.testing.assert_allclose(rise(again), RISE / 2.0, atol=CLOSURE_M)


def test_a_tilted_tensor_keeps_its_vertical_conductivity_and_warns(scratch):
    grid = box_grid("regular", 60.0, 20.0, 10.0)
    model = two_layers(grid, angles={"angle2": np.full((2, grid.n_cells), 5.0)})
    with pytest.warns(UserWarning, match="up to 1.4 times too thick"):
        sim = mf6.build(model, mf6.Options(), Call.local(scratch))
    np.testing.assert_array_equal(sim.native["gwf"].npf.k33.get_data(), model.K33)
