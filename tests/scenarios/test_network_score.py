"""The network score from a sealed run and from the arrays of a solve still in memory.

The first test runs the small transient project of `tests/small_project.py` twice: once end
to end by `run`, scored on the sealed folder, once by `prepare` + `solve` + `read` into a
`MemoryStore`, scored from the arrays of the solve through `ground_of_model`,
`prepare_network` and `score_release`. The two paths must give the same numbers, because a
calibration trial has no sealed run.

The second test is a table of options on a hand-made hillslope of five cells in a row, where
every distance is known by hand. The cells are 10, 20, 10, 10, 10 m wide, so their centres sit
at x = 5, 20, 35, 45, 55 m and the descent walks east with edge lengths 15, 15, 10, 10 m. The
ground falls 50, 40, 30, 20, 10 m, so cell 4 is the outlet, the catchment is every cell and
the longest descent L_cap is 50 m. A release on cells 1 and 2 closes into the network
{1, 2, 3, 4}; against the mapped cells {3, 4} the descent distances are 25, 10, 0, 0 m, so
D_so is 8.75 m by cell and 12 m by area, and D_os is 0.
"""

from __future__ import annotations

from pathlib import Path

import geopandas as gpd
import numpy as np
import pytest
from shapely.geometry import LineString

from hydromodpy.budget import RELEASE_TERMS, release_per_cell
from hydromodpy.call import Call
from hydromodpy.grid import Grid
from hydromodpy.pipeline.prepare import prepare, solver_of
from hydromodpy.pipeline.run import run
from hydromodpy.runs.network import (
    NetworkGround,
    ground_of_model,
    ground_of_run,
    network_criterion,
    prepare_network,
    score_release,
)
from hydromodpy.runs.network_options import NetworkOptions
from hydromodpy.solvers import read, solve
from hydromodpy.store import MemoryStore
from hydromodpy.terrain.streams import table_name
from tests.small_project import small


def _hillslope(widths=(10.0, 20.0, 10.0, 10.0, 10.0)) -> Grid:
    """One row of five cells of the given widths, 10 m high, row 0 at the north."""
    edges = np.cumsum([0.0, *widths])
    n = len(widths)
    vertices = np.asarray([(x, y) for y in (0.0, 10.0) for x in edges], dtype=float)
    cells = np.asarray([[i, i + 1, n + 2 + i, n + 1 + i] for i in range(n)], dtype=np.int64)
    centres = np.asarray([((edges[i] + edges[i + 1]) / 2.0, 5.0) for i in range(len(widths))])
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=centres,
        engine="regular",
        shape=(1, len(widths)),
        crs="EPSG:2154",
        center_kind="cell_center",
    )


def _ground(grid: Grid) -> NetworkGround:
    """The hillslope ground: 50 to 10 m eastward, all cells active, outlet cell 4."""
    n = grid.n_cells
    return NetworkGround(
        grid=grid,
        altitude=50.0 - 10.0 * np.arange(n, dtype=float),
        area=grid.area,
        active=np.ones(n, dtype=bool),
        open_water=None,
        outlet_face=n - 1,
        catchment=None,
        mean_recharge=1.0e-9,
        dam_foot=np.empty(0, dtype=np.int64),
    )


def _release(cells=(1, 2), value=1.0e-6, n_times: int = 1) -> np.ndarray:
    """A release on `cells`; over 12 months it runs in the 6 odd ones only."""
    stack = np.zeros((n_times, 5))
    if n_times > 1:
        stack[1::2, list(cells)] = value  # the 6 odd months
    else:
        stack[0, list(cells)] = value
    return stack if n_times > 1 else stack[0]


def _monthly_bounds_2001() -> np.ndarray:
    from hydromodpy.time import axis

    year = axis("2001-01-01", "2001-12-31", "1 month")
    ends = year.ends.astype("datetime64[s]").astype(np.int64)
    starts = np.concatenate([[year.start.astype("datetime64[s]").astype(np.int64)], ends[:-1]])
    return np.column_stack([starts, ends])


def _observed_mask(cells=(3, 4)) -> np.ndarray:
    mask = np.zeros(5, dtype=bool)
    mask[list(cells)] = True
    return mask


@pytest.mark.parametrize(
    "options, release, observed, expected",
    [
        # one state, mapped cells {3, 4}: D_so = (25 + 10 + 0 + 0) / 4, D_os = 0
        (dict(), _release(), _observed_mask(), 8.75),
        # area weights: (25 * 200 + 10 * 100) / 500
        (dict(weighting="area"), _release(), _observed_mask(), 12.0),
        # a line from (36, 5) to (44, 5) crosses only the segment between cells 2 and 3
        (dict(drawn_by="crossing"), _release(), "line", 3.75),
        (dict(drawn_by="touch"), _release(), "line", 3.75),
        # D4 and D8 walk the same single row
        (dict(neighbours="D4"), _release(), _observed_mask(), 8.75),
        (dict(neighbours="D8"), _release(), _observed_mask(), 8.75),
        # a threshold above the release leaves the network empty: signed = -L_cap = -50
        (dict(seepage_threshold=1.0e4), _release(), _observed_mask(), -50.0),
        # the maximal extent of a seasonal release, geometric visible flow
        (dict(state="maximal", visible_flow="0 L/s"), _release(n_times=12), _observed_mask(), 8.75),
        # 1 L/s is above the 2e-6 m3/s the two seeping cells route: the extent is empty
        (
            dict(state="maximal", visible_flow="1 L/s"),
            _release(n_times=12),
            _observed_mask(),
            -50.0,
        ),
        # minimal with one dry step allowed: 6 flowing steps of 12 is not enough
        (
            dict(state="minimal", visible_flow="0 L/s"),
            _release(n_times=12),
            _observed_mask(),
            -50.0,
        ),
        # dry at most 11 months leaves one flowing step enough
        (
            dict(state="minimal", visible_flow="0 L/s", dry_at_most="11 months"),
            _release(n_times=12),
            _observed_mask(),
            8.75,
        ),
        # the July state of the seasonal stack is a flowing one
        (
            dict(state="2001-07-01", visible_flow="0 L/s"),
            _release(n_times=12),
            _observed_mask(),
            8.75,
        ),
    ],
)
def test_the_options_on_the_hillslope(options, release, observed, expected):
    grid = _hillslope()
    ground = _ground(grid)
    if isinstance(observed, str):
        frame = gpd.GeoDataFrame(
            {"FID": [1]}, geometry=[LineString([(36.0, 5.0), (44.0, 5.0)])], crs=grid.crs
        )
        observed = frame
    bounds = _monthly_bounds_2001() if release.ndim == 2 else None
    prepared = prepare_network(ground, observed, NetworkOptions(**options))
    score = score_release(prepared, release, bounds)
    assert score.signed == pytest.approx(expected)
    assert score.gap == pytest.approx(abs(expected))
    if expected > 0.0:
        assert score.mean == pytest.approx(0.5 * expected)
        extent = release.ndim == 2 and options.get("state") in ("maximal", "minimal", "auto")
        assert score.years == ((2001,) if extent else ())
    else:
        assert np.isnan(score.mean), "the mean offset of a network that is not there"
        assert np.isnan(score.components["D_optim"])


def test_the_verdict_names_the_distance_over_the_valid_length():
    """D_optim = 4.375 m over a valid length of 4 m is said in words."""
    prepared = prepare_network(
        _ground(_hillslope()), _observed_mask(), NetworkOptions(valid_length="4 m")
    )
    score = score_release(prepared, _release(), None)
    assert score.components["D_optim"] == pytest.approx(4.375)
    assert any("lies 4 m from the mapped one, more than the 4 m" in word for word in score.verdict)


def test_the_frequency_counts_the_flowing_steps():
    prepared = prepare_network(
        _ground(_hillslope()), _observed_mask(), NetworkOptions(visible_flow="0 L/s")
    )
    score = score_release(prepared, _release(n_times=12), _monthly_bounds_2001())
    np.testing.assert_allclose(score.frequency, [0.0, 0.5, 0.5, 0.5, 0.5])


def test_a_run_and_its_solve_in_memory_give_the_same_score(scratch: Path):
    """`ground_of_run` + the stored release against `ground_of_model` + the solve arrays."""
    project = small(scratch, 'run.name="net"', 'run.precision="exact"')
    done = run(project)
    assert done.status == "completed"
    grid = done.grid()
    lines = gpd.GeoDataFrame(
        {"FID": [1]}, geometry=[LineString([(950.0, 0.0), (950.0, 1000.0)])], crs=grid.crs
    )
    for options in (dict(seepage_threshold=0.0, visible_flow="0 L/s"), dict()):
        from_run = network_criterion(done, lines, **options)
        call = Call.local(project.root)
        scene = prepare(project, call)
        name, solver_options = solver_of(project)
        sim = solve(scene.model, name, solver_options, call)
        store = MemoryStore()
        read(sim, store, None)
        release = release_per_cell(
            {key: value for key, value in store.fields.items() if key in RELEASE_TERMS}
        )
        prepared = prepare_network(
            ground_of_model(scene.model, scene.site), lines, NetworkOptions(**options)
        )
        score = score_release(prepared, release, store.time_bounds)
        assert score.signed == pytest.approx(from_run["J_signed"])
        assert score.gap == pytest.approx(from_run["distance_gap"])
        assert score.mean == pytest.approx(from_run["distance_mean"])
        assert score.years == tuple(from_run["years"])
        np.testing.assert_allclose(score.frequency, from_run["flow_frequency"].values)
        for key, value in score.components.items():
            assert value == pytest.approx(from_run[key])
        # the ground of the run and the ground of the model are the same arrays
        ground_run = ground_of_run(done)
        ground_model = ground_of_model(scene.model, scene.site)
        assert ground_run.outlet_face == ground_model.outlet_face
        assert ground_run.catchment is None and ground_model.catchment is None
        assert ground_run.mean_recharge == pytest.approx(ground_model.mean_recharge)
        np.testing.assert_array_equal(ground_run.altitude, ground_model.altitude)
        np.testing.assert_array_equal(ground_run.area, ground_model.area)
        np.testing.assert_array_equal(ground_run.active, ground_model.active)
        np.testing.assert_array_equal(ground_run.open_water, ground_model.open_water)


def test_the_reference_role_of_a_run_is_scored_by_name(scratch: Path):
    """`observed="reference"` reads the table the run stores, through the same functions."""
    project = small(scratch, 'run.name="named"', 'run.precision="exact"')
    done = run(project)
    assert table_name("reference") not in done.tables()  # a synthetic site stores no map
    grid = done.grid()
    lines = gpd.GeoDataFrame(
        {"FID": [1]}, geometry=[LineString([(950.0, 0.0), (950.0, 1000.0)])], crs=grid.crs
    )
    by_name = network_criterion(done, lines, seepage_threshold=0.0, visible_flow="0 L/s")
    prepared = prepare_network(
        ground_of_run(done), lines, NetworkOptions(seepage_threshold=0.0, visible_flow="0 L/s")
    )
    data = done.dataset()
    score = score_release(
        prepared,
        np.asarray(done.field("groundwater_release").values, dtype="float64"),
        np.asarray(data["time_bounds"].values),
    )
    assert score.gap == pytest.approx(by_name["distance_gap"])
