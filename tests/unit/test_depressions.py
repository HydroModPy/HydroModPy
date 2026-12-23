"""The depressions of a DEM: what a breach digs, what a fill raises, on DEMs drawn by hand."""

from __future__ import annotations

import numpy as np
import pytest

from hydromodpy.terrain import depressions as dp
from hydromodpy.terrain import drainage

STEP = 1e-9


@pytest.mark.parametrize(
    ("highest", "cell", "step"),
    [
        # 15 digits, 3 of them before the point, and a diagonal of 106.07 m rounded up to 107
        (168.1, 75.0, 107e-12),
        (71.0, 25.0, 36e-13),
        (1200.0, 25.0, 36e-11),
    ],
)
def test_the_step_on_a_flat_is_the_last_digit_of_an_elevation(highest, cell, step):
    assert dp.flat_step(highest, cell, cell) == pytest.approx(step, rel=1e-12)
    assert highest + dp.flat_step(highest, cell, cell) > highest


PIT, SILL = 3, 5
"""Columns of the pit and of the top of its barrier, on the middle row."""


def valley() -> np.ndarray:
    """A valley along the middle row that goes down to the east. A pit at 50 m lies behind a
    barrier of three cells whose top is at 62 m, and the walls are above 100 m."""
    rows, _ = np.mgrid[0:11, 0:11]
    dem = 100.0 + 5.0 * np.abs(rows - 5)
    dem[5] = [90.0, 80.0, 70.0, 50.0, 60.0, 62.0, 60.0, 40.0, 30.0, 20.0, 10.0]
    return dem


def test_a_breach_raises_the_pit_and_cuts_the_top_of_its_barrier():
    dem = valley()
    done = dp.breach(dem, STEP, 100)
    moved = np.argwhere(np.abs(done - dem) > 1e-6).tolist()
    assert moved == [[5, PIT], [5, SILL]]
    # the pit goes up to its lowest neighbour, and the channel leaves at that level
    assert done[5, PIT] == pytest.approx(60.0) and done[5, SILL] == pytest.approx(60.0)
    assert np.all(np.diff(done[5]) < 0.0)  # the water goes down all the way


@pytest.mark.parametrize(
    ("limits", "is_dug"),
    [
        ({"max_steps": 3}, True),  # the three cells of the barrier
        ({"max_steps": 2}, False),
        ({"max_steps": 3, "max_cost": 2.1}, True),  # 2 m to remove, on the top cell
        ({"max_steps": 3, "max_cost": 1.9}, False),
    ],
)
def test_a_breach_stays_within_its_limits(limits, is_dug):
    dem = valley()
    done = dp.breach(dem, STEP, **limits)
    assert bool(np.any(dem - done > 1e-6)) is is_dug


def test_a_pit_whose_way_out_is_the_edge_of_the_grid_is_not_dug():
    dem = np.full((5, 5), 10.0)
    dem[1:4, 1:4], dem[2, 2] = 8.0, 6.0
    done = dp.breach(dem, STEP, 100)
    assert np.all(done >= dem)


def test_a_breach_ends_at_a_hole_with_no_data():
    dem = valley()
    dem[5, SILL + 1] = np.nan
    done = dp.breach(dem, STEP, 100)
    assert np.argwhere(np.isnan(done)).tolist() == [[5, SILL + 1]]
    assert done[5, SILL] == pytest.approx(60.0)


def test_a_fill_raises_the_pit_to_its_spill_and_slopes_it_to_the_outlet():
    dem = valley()
    done = dp.fill(dem, STEP)
    pool = [PIT, PIT + 1]
    np.testing.assert_allclose(done[5, pool], [62.0 + 2 * STEP, 62.0 + STEP], rtol=0, atol=1e-13)
    assert np.all(np.diff(done[5]) < 0.0)
    done[5, pool] = dem[5, pool]
    assert np.array_equal(done, dem)  # nothing else moved


def test_the_functions_leave_their_input_alone():
    dem = valley()
    before = dem.copy()
    dp.breach(dem, STEP, 100)
    dp.fill(dem, STEP, before)
    assert np.array_equal(dem, before)


# -- following the water --------------------------------------------------------------------


def test_a_weight_goes_down_to_the_last_cell():
    # 0 -> 2, 1 -> 2, 2 -> 3, and 4 alone
    total, circling = drainage.accumulate(np.array([2, 2, 3, -1, -1]), np.array([1, 2, 4, 8, 16]))
    assert total.tolist() == [1, 2, 7, 15, 16] and circling == 0


def test_a_circle_is_counted():
    receiver = np.array([1, 0, 1, -1])  # 0 and 1 drain to each other, 2 drains into them
    assert drainage.accumulate(receiver, np.ones(4, dtype=np.int64))[1] == 2
    assert drainage.upstream(receiver, 3).tolist() == [False, False, False, True]


def test_upstream_is_every_cell_whose_water_passes_by_the_outlet():
    receiver = np.array([2, 2, 3, 5, 5, -1])
    assert drainage.upstream(receiver, 3).tolist() == [True, True, True, True, False, False]


def test_a_loop_is_compiled_where_nothing_can_be_written(monkeypatch):
    from hydromodpy.terrain import compiled

    def refuse(**options):
        raise RuntimeError("cannot cache function: no locator available")

    real = compiled.njit
    monkeypatch.setattr(compiled, "njit", lambda *f, **k: refuse(**k) if k else real(*f))
    assert compiled.compiled(lambda x: x + 1)(2) == 3
