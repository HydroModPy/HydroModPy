"""The particle figures on a hand-made run with a hand-made `particle_tracks` table.

The run is `tests.unit.run_folders.make_run` (5 x 4 cells of 10 m, 3 layers, 12 months of 2002)
completed with `particle_tracks` tables and a `[transport.<label>]` section. Every expected
number is worked out by hand from the arrays of `run_folders`:

- cell f has its centre at ((f % 4 + 0.5) * 10, (5 - f // 4 - 0.5) * 10); `grid.locate` puts a
  point on a shared edge in the cell east or south of it, so a release at (10, 45) is in cell 1;
- `budget_recharge[t, l, f] = (f + 1) * 2**-20` m3/s on the active cells 0-15, so the recharge of
  a cell is 3 * (f + 1) * 2**-20 m3/s and the domain flow is 408 * 2**-20 m3/s;
- the periods of 2002 last 31, 28, ... days, so a mean over them weighted by their length is
  not the plain mean: January alone weighs 31 / 365 of the year;
- the head is 100 + 10 * layer + cell over layers of 10 m (top 60 - 10 * layer), so the saturated
  volume of the 16 active cells is 3 * 10 * 100 * 16 = 48 000 m3 and the pore volume is
  0.2 * 48 000 = 9 600 m3.

The particles of `tracks_frame`: 0 goes from cell 0 to cell 1 in T1 s and leaves (status 5), 1
from cell 2 to cell 3 in T2 s and leaves, 2 goes from cell 4 to cell 5 in T3 s and is stopped at
the stop time (status 10, still in the aquifer), 3 is released in cell 6 with two records at the same
point and never moves.
"""

from __future__ import annotations

import inspect
from pathlib import Path

import geopandas
import numpy as np
import pandas as pd
import pytest
from matplotlib.collections import LineCollection
from matplotlib.figure import Figure

from hydromodpy.errors import DisplayError
from hydromodpy.figures import particles, theme
from hydromodpy.figures.quantities import SHOWN
from hydromodpy.runs.run import Run
from hydromodpy.runs.zarr_store import FolderStore
from hydromodpy_annex import pathlines
from tests.unit.run_folders import CONFIG, N_CELLS, N_LAYERS, make_run, time_of

T1, T2, T3 = 1.0e7, 2.0e7, 5.0e6  # s, the travel times of particles 0, 1 and 2
POROSITY = 0.2
YEAR_S = 365.25 * 86400.0  # s, the factor of SHOWN["duration"]
JAN_S = 31 * 86400.0  # s, the length of the first period, January 2002
FEB_S = 28 * 86400.0  # s, the length of the second period, February 2002
YEAR_2002_S = 365 * 86400.0  # s, the length of the 12 periods of 2002


def centre(cell: int) -> tuple[float, float]:
    """The (x, y) of the centre of a cell of the 5 x 4 mesh."""
    return ((cell % 4 + 0.5) * 10.0, (5 - cell // 4 - 0.5) * 10.0)


def _frame(rows: list[dict], transport: str) -> pd.DataFrame:
    return (
        pd.DataFrame(rows)
        if rows
        else pd.DataFrame(
            columns=["transport", "particle", "step", "time", "x", "y", "z", "status", "reason"]
        )
    )


def _records(transport: str, particle: int, cells: list[int], times: list[float], status: float):
    rows = []
    for step, (cell, time) in enumerate(zip(cells, times)):
        x, y = centre(cell)
        rows.append(
            {
                "transport": transport,
                "particle": particle,
                "step": step,
                "time": time,
                "x": x,
                "y": y,
                "z": 0.0,
                "status": 1 if step == 0 else status,
                "reason": 0 if step == 0 else 3,
            }
        )
    return rows


def tracks_frame(transport: str = "particles") -> pd.DataFrame:
    """The four particles above, one row per recorded position."""
    rows = []
    for particle, (start, end, span, status) in enumerate(
        [(0, 1, T1, 5), (2, 3, T2, 5), (4, 5, T3, 10), (6, 6, 0.0, 5)]
    ):
        cells = [start, start] if span == 0.0 else [start, end]
        times = [0.0, 0.0] if span == 0.0 else [0.0, span]
        rows += _records(transport, particle, cells, times, status)
    return _frame(rows, transport)


def release_frame(transport: str = "rel") -> pd.DataFrame:
    """Particles released in cells 0, 3, 8 and 9 (a hull of release points), and one still in
    the aquifer in cell 4."""
    rows = []
    for particle, (start, end, span, status) in enumerate(
        [(0, 1, 1.0e7, 5), (2, 3, 3.0e7, 5), (8, 9, 2.0e7, 5), (9, 10, 4.0e7, 5), (4, 5, 5.0e6, 10)]
    ):
        rows += _records(transport, particle, [start, end], [0.0, span], status)
    return _frame(rows, transport)


def backward_frame(transport: str = "bw") -> pd.DataFrame:
    """Two particles of a backward tracking: 0 -> 15 in 1e7 s, 15 -> 0 in 2e7 s."""
    rows = _records(transport, 0, [0, 15], [0.0, 1.0e7], 5)
    rows += _records(transport, 1, [15, 0], [0.0, 2.0e7], 5)
    return _frame(rows, transport)


def edge_frame(transport: str = "edge") -> pd.DataFrame:
    """One particle released exactly on the edge between cells 0 and 1, at (10, 45)."""
    row = {
        "transport": transport,
        "particle": 0,
        "step": 0,
        "time": 0.0,
        "x": 10.0,
        "y": 45.0,
        "z": 0.0,
        "status": 1,
        "reason": 0,
    }
    other = dict(row, step=1, time=1.0e6, x=15.0, y=45.0, status=5, reason=3)
    return _frame([row, other], transport)


def many_tracks_frame(count: int = 1000, transport: str = "many") -> pd.DataFrame:
    """`count` particles, each from an active cell to the next one in 1e6 s, all left (status 5)."""
    rows = []
    for particle in range(count):
        rows += _records(transport, particle, [particle % 16, (particle + 1) % 16], [0.0, 1.0e6], 5)
    return _frame(rows, transport)


def na_tracks_frame(transport: str = "mp") -> pd.DataFrame:
    """Two particles whose solver wrote no status (NA), as MODPATH does."""
    rows = _records(transport, 0, [0, 1], [0.0, T1], np.nan)
    rows += _records(transport, 1, [2, 3], [0.0, T2], np.nan)
    return _frame(rows, transport)


def particles_run(
    root: Path,
    *frames: pd.DataFrame,
    direction: str | None = None,
    porosity: float | None = POROSITY,
    fields: dict[str, np.ndarray] | None = None,
    drop_recharge: bool = False,
    budgets: pd.DataFrame | None = None,
    basin: np.ndarray | None = None,
) -> Run:
    """A sealed run with a `[transport.<label>]` section and the given tables and fields."""
    run = make_run(root)
    names = sorted({frame["transport"].iloc[0] for frame in frames if len(frame)})
    section = ""
    for name in names:
        section += f'[transport.{name}]\nsolver = "modflow6_prt"\n'
        if porosity is not None:
            section += f"porosity = {porosity}\n"
        if direction is not None:
            section += f'direction = "{direction}"\n'
    (run.path / "config.toml").write_text(CONFIG + "\n" + section, encoding="utf-8")
    store = FolderStore(run.path, run.run_id, n_cells=N_CELLS, n_layers=N_LAYERS, precision="exact")
    store.write_time(*time_of())
    if drop_recharge:
        del store.root()["budget_recharge"]
    for name, values in (fields or {}).items():
        store.write_field(name, values)
    if budgets is not None:
        store.write_table("budgets", budgets)
    if basin is not None:
        store.write_array("descent_basin", basin, ("face",), {"basin_rule": "near_point"})
    for frame in frames:
        store.write_table("particle_tracks", frame)
    return run


@pytest.fixture
def run(scratch) -> Run:
    return particles_run(scratch, tracks_frame())


def recharge_of(cell: int) -> float:
    """The recharge flow of a cell, m3/s: 3 layers * (cell + 1) * 2**-20."""
    return 3.0 * (cell + 1) * 2.0**-20


DOMAIN_FLOW = 408.0 * 2.0**-20  # m3/s, the recharge of the 16 active cells
PORE = POROSITY * 3 * 10 * 100 * 16  # m3


# -- the numbers ------------------------------------------------------------------------------


def test_residence_times_table_numbers(run):
    table = particles.residence_times_table(run)
    assert list(table["particle"]) == [0, 1, 2, 3]
    np.testing.assert_allclose(table["travel_time"][:3], [T1, T2, T3])
    assert np.isnan(table["travel_time"][3])  # never moved
    np.testing.assert_allclose(table["weight"], [recharge_of(c) for c in (0, 2, 4, 6)])
    assert list(table["still_in_aquifer"]) == [False, False, True, False]
    assert not table["status_unknown"].any()
    # the two particles that left, weighted by the recharge of their release cells 0 and 2
    assert table.attrs["mean_s"] == pytest.approx(
        (recharge_of(0) * T1 + recharge_of(2) * T2) / (recharge_of(0) + recharge_of(2))
    )
    assert table.attrs["median_s"] == pytest.approx(T2)
    assert table.attrs["turnover_s"] == pytest.approx(PORE / DOMAIN_FLOW)
    assert table.attrs["transport"] == "particles"
    assert not table.attrs["backward"]


def test_the_cell_of_a_point_is_found_by_containment_not_by_nearest_centre(scratch):
    run = particles_run(scratch, edge_frame())
    table = particles.residence_times_table(run, transport="edge")
    # the release at (10, 45) lies on the edge between cells 0 and 1: it is in cell 1
    assert table["weight"][0] == pytest.approx(recharge_of(1))


def test_turnover_without_porosity_sums_the_specific_yield_cell_by_cell(scratch):
    sy = np.where(np.arange(N_CELLS) < 8, 0.3, 0.001)
    sy = np.broadcast_to(sy[None, :], (N_LAYERS, N_CELLS)).copy()
    head = np.broadcast_to(
        100.0 + 10.0 * np.arange(N_LAYERS)[:, None] + np.arange(N_CELLS), (12, N_LAYERS, N_CELLS)
    ).copy()
    head[:, 0, 8:16] = 55.0  # the top layer of cells 8-15 is half saturated: 5 m of 10 m
    head[:, :, 16:] = np.nan
    run = particles_run(
        scratch, tracks_frame(), porosity=None, fields={"specific_yield": sy, "head": head}
    )
    # pore volume: cells 0-7 hold 0.3 * 30 m * 100 m2, cells 8-15 hold 0.001 * 25 m * 100 m2
    pore = 8 * 0.3 * 30 * 100 + 8 * 0.001 * 25 * 100
    table = particles.residence_times_table(run)
    assert table.attrs["turnover_s"] == pytest.approx(pore / DOMAIN_FLOW)


def test_turnover_uses_the_head_of_the_last_period(scratch):
    head = np.broadcast_to(65.0 - np.arange(12)[:, None, None], (12, N_LAYERS, N_CELLS)).copy()
    head[:, :, 16:] = np.nan
    run = particles_run(scratch, tracks_frame(), fields={"head": head})
    # at the last period the top layer holds 65 - 11 - 50 = 4 m of water, the two others 10 m
    pore = POROSITY * (4 + 10 + 10) * 100 * 16
    table = particles.residence_times_table(run)
    assert table.attrs["turnover_s"] == pytest.approx(pore / DOMAIN_FLOW)


def test_the_recharge_is_weighted_by_the_length_of_the_periods(scratch):
    recharge = np.zeros((12, N_LAYERS, N_CELLS))
    recharge[0] = (np.arange(N_CELLS) + 1.0)[None, :] * 2.0**-20  # January only
    run = particles_run(scratch, tracks_frame(), fields={"budget_recharge": recharge})
    table = particles.residence_times_table(run)
    assert table["weight"][0] == pytest.approx(3.0 * 2.0**-20 * JAN_S / YEAR_2002_S)
    assert table.attrs["turnover_s"] == pytest.approx(PORE / (DOMAIN_FLOW * JAN_S / YEAR_2002_S))


def test_the_flow_covers_the_same_cells_as_the_pore_volume(scratch):
    # recharge on the inactive cells too: the flow of the turnover must leave them out
    recharge = np.broadcast_to(
        ((np.arange(N_CELLS) + 1.0) * 2.0**-20)[None, None, :], (12, N_LAYERS, N_CELLS)
    ).copy()
    run = particles_run(scratch, tracks_frame(), fields={"budget_recharge": recharge})
    table = particles.residence_times_table(run)
    assert table.attrs["turnover_s"] == pytest.approx(PORE / DOMAIN_FLOW)


def test_without_the_recharge_field_the_flow_comes_from_the_domain_rows_of_budgets(scratch):
    budgets = pd.DataFrame(
        {
            "timestep": [0, 1, 0, 1],
            "zone_id": ["domain", "domain", "catchment", "catchment"],
            "term": ["budget_recharge"] * 4,
            "flux_in": [0.5, 0.25, 1.0e-4, 1.0e-4],
            "flux_out": [0.0] * 4,
            "unit": ["m3 s-1"] * 4,
        }
    )
    run = particles_run(scratch, tracks_frame(), drop_recharge=True, budgets=budgets)
    table = particles.residence_times_table(run)
    flow = (0.5 * JAN_S + 0.25 * FEB_S) / (JAN_S + FEB_S)
    assert table.attrs["turnover_s"] == pytest.approx(PORE / flow)
    assert (table["weight"] == 1.0).all()  # no field: every particle weighs the same


def test_without_any_recharge_the_figure_is_drawn_without_the_law(scratch):
    budgets = pd.DataFrame(
        {
            "timestep": [0, 1],
            "zone_id": ["catchment", "catchment"],
            "term": ["budget_recharge", "budget_drain"],
            "flux_in": [0.0, 0.0],  # the original recharge row of the run, set to zero
            "flux_out": [0.0, 2.5e-5],
            "unit": ["m3 s-1"] * 2,
        }
    )
    run = particles_run(scratch, tracks_frame(), drop_recharge=True, budgets=budgets)
    table = particles.residence_times_table(run)
    assert np.isnan(table.attrs["turnover_s"])
    assert "no recharge" in table.attrs["turnover_why"]
    assert (table["weight"] == 1.0).all()
    fig = particles.residence_times(run)
    ax = fig.axes[0]
    assert len(ax.lines) == 3  # the step and the mean and median lines, no dashed law
    assert any("no exponential law" in t.get_text() for t in ax.texts)


def test_without_a_kept_porosity_only_the_law_is_refused(scratch):
    run = particles_run(scratch, tracks_frame(), porosity=None)
    table = particles.residence_times_table(run)
    assert np.isnan(table.attrs["turnover_s"])
    assert "no porosity" in table.attrs["turnover_why"]
    fig = particles.residence_times(run)  # drawn, without the dashed line
    assert len(fig.axes[0].lines) == 3


def test_a_solver_that_writes_no_status_is_said_unknown(scratch):
    run = particles_run(scratch, na_tracks_frame())
    table = particles.residence_times_table(run, transport="mp")
    assert table["status_unknown"].all()
    assert not table["still_in_aquifer"].any()
    fig = particles.residence_times(run, transport="mp")
    assert "status unknown for 2" in fig.axes[0].get_title(loc="right")


def test_an_empty_particle_tracks_table_is_refused(scratch):
    run = particles_run(scratch, tracks_frame().iloc[0:0])
    with pytest.raises(DisplayError, match="holds no particle") as error:
        particles.residence_times_table(run)
    assert error.value.code == "E700"


def test_travel_time_table_maps_the_time_of_the_particle_released_in_each_cell(scratch):
    run = particles_run(scratch, release_frame())
    table = particles.travel_time_table(run, transport="rel")
    values = table["travel_time"].to_numpy()
    still = table["still_in_aquifer"].to_numpy()
    np.testing.assert_allclose(values[[0, 2, 8, 9]], [1.0e7, 3.0e7, 2.0e7, 4.0e7])
    # cell 1 lies midway on the edge between the release cells 0 and 2: the linear interpolation
    assert values[1] == pytest.approx(2.0e7)
    assert np.isnan(values[4]) and still[4]  # its particle is still in the aquifer
    assert table.attrs["still_cells"] == 1
    assert np.isnan(values[16:]).all() and not still[16:].any()  # nothing on the inactive cells


def test_backward_tracking_weighs_and_ages_at_the_last_record(scratch):
    run = particles_run(scratch, backward_frame(), direction="backward")
    table = particles.residence_times_table(run, transport="bw")
    # the water entered at the last record: particle 0 in cell 15, particle 1 in cell 0
    np.testing.assert_allclose(table["weight"], [recharge_of(15), recharge_of(0)])
    assert table.attrs["mean_s"] == pytest.approx(
        (recharge_of(15) * 1.0e7 + recharge_of(0) * 2.0e7) / (recharge_of(15) + recharge_of(0))
    )
    fig = particles.particle_tracks(run, transport="bw", ends=True)
    ax = fig.axes[0]
    assert set(ax.get_legend_handles_labels()[1]) == {"enters", "leaves"}
    lines = [
        c for c in ax.collections if isinstance(c, LineCollection) and c.get_array() is not None
    ]
    # the age runs from the entry end: the segment of each two-record path ends at age 0
    np.testing.assert_allclose(lines[0].get_array(), [0.0, 0.0])
    enters = {line.get_label(): line.get_xydata() for line in ax.lines if line.get_label()}
    # the dot marks where the water enters: the last record of a backward path
    np.testing.assert_allclose(enters["enters"], [centre(15), centre(0)])
    np.testing.assert_allclose(enters["leaves"], [centre(0), centre(15)])
    assert (
        particles.travel_time(run, transport="bw").axes[0].get_title(loc="left")
        == "Age of the water"
    )


# -- the figures ------------------------------------------------------------------------------


def _path_collection(ax):
    lines = [
        c for c in ax.collections if isinstance(c, LineCollection) and c.get_array() is not None
    ]
    return max(lines, key=lambda c: len(c.get_segments()))


def test_particle_tracks_draws_the_paths_coloured_by_the_age(run):
    fig = particles.particle_tracks(run)
    assert isinstance(fig, Figure)
    assert len(fig.axes) == 2  # the map and its colour bar
    ax = fig.axes[0]
    assert ax.get_title(loc="left") == "Age of the water"
    assert (
        ax.get_title(loc="right").strip() == "3 of 4 drawn\n1 never moved"
    )  # the fourth never moved
    paths = _path_collection(ax)
    assert len(paths.get_segments()) == 3
    factor = SHOWN["duration"].factor
    # each path is one segment here, with the age at its end, in years
    np.testing.assert_allclose(sorted(paths.get_array()), np.sort([T1, T2, T3]) * factor)
    # the colour scale stops at the 99th percentile of the end travel times, in years
    assert paths.norm.vmax == pytest.approx(np.percentile([T1, T2, T3], 99.0) * factor)
    assert fig.axes[1].get_ylabel() == "Age of the water (years)"
    assert ax.get_legend() is None  # nothing to name: the ends are drawn when they are asked


def test_the_thinning_is_a_seeded_draw_not_one_in_k(scratch):
    run = particles_run(scratch, many_tracks_frame())
    fig = particles.particle_tracks(run, transport="many")
    ax = fig.axes[0]
    assert ax.get_title(loc="right").strip() == "350 of 1000 drawn"
    assert len(_path_collection(ax).get_segments()) == 350
    again = particles.particle_tracks(run, transport="many")
    np.testing.assert_allclose(
        _path_collection(again.axes[0]).get_segments()[0], _path_collection(ax).get_segments()[0]
    )


def test_the_paths_of_the_catchment_are_coloured_the_others_are_grey(scratch):
    basin = np.zeros(N_CELLS, bool)
    basin[:10] = True
    rows = _records("cat", 0, [0, 1], [0.0, 1.0e7], 5)
    rows += _records("cat", 1, [12, 13], [0.0, 2.0e7], 5)
    run = particles_run(scratch, _frame(rows, "cat"), basin=basin)
    fig = particles.particle_tracks(run, transport="cat")
    ax = fig.axes[0]
    assert (
        "relief" not in inspect.signature(particles.particle_tracks).parameters["overlays"].default
    )
    assert not ax.images  # no relief by default
    coloured = _path_collection(ax)
    grey = [
        c
        for c in ax.collections
        if isinstance(c, LineCollection) and c.get_label() == "outside the catchment"
    ]
    assert len(grey) == 1 and len(grey[0].get_segments()) == 1
    from matplotlib.colors import to_rgba

    assert (grey[0].get_facecolor() == to_rgba(theme.Style().series_colours[-1])).all()
    assert len(coloured.get_segments()) == 1


def test_the_ends_are_two_point_markers_without_edge_and_the_legend_is_out_of_the_data(run):
    fig = particles.particle_tracks(run, ends=True)
    ax = fig.axes[0]
    fig.canvas.draw()
    ends = [line for line in ax.lines if line.get_label() in ("enters", "leaves")]
    assert len(ends) == 2
    for line in ends:
        assert line.get_markersize() == 2
        assert line.get_markeredgecolor() == "none"
    legend = ax.get_legend()
    assert legend is not None
    assert not legend.get_window_extent().overlaps(ax.get_window_extent())


def test_particle_tracks_over_a_field_draws_the_paths_in_one_colour(run):
    fig = particles.particle_tracks(run, variable="head")
    ax = fig.axes[0]
    assert ax.get_title(loc="left") == "Hydraulic head (m)"
    assert ax.get_title(loc="right").strip() == "3 of 4 drawn\n1 never moved"
    lines = [c for c in ax.collections if isinstance(c, LineCollection)]
    paths = max(lines, key=lambda c: len(c.get_segments()))
    assert paths.get_array() is None  # one colour, the field carries the scale
    assert fig.axes[1].get_ylabel() == "Hydraulic head (m)"


def test_travel_time_maps_the_cells_on_a_log_scale_between_the_2nd_and_98th_percentile(run):
    fig = particles.travel_time(run)
    ax, bar = fig.axes
    assert ax.get_title(loc="left").startswith("Travel time to the exit")
    assert "1 cells still in the aquifer at the end" in ax.get_title(loc="left")
    assert bar.get_ylabel() == "Travel time to the exit (years)"
    assert bar.get_yscale() == "log"
    assert "seepage" in inspect.signature(particles.travel_time).parameters["overlays"].default
    values = particles.travel_time_table(run)["travel_time"].to_numpy()
    active = np.arange(N_CELLS) < 16
    shown = values[active]
    shown = shown[np.isfinite(shown) & (shown > 0)] / YEAR_S
    mesh = next(c for c in ax.collections if getattr(c, "norm", None) is not None)
    assert mesh.norm.vmin == pytest.approx(np.percentile(shown, 2.0))
    assert mesh.norm.vmax == pytest.approx(np.percentile(shown, 98.0))


def test_the_log_axis_of_the_distribution_has_a_positive_floor(scratch):
    recharge = np.broadcast_to(
        ((np.arange(N_CELLS) + 1.0) * 2.0**-20)[None, None, :], (12, N_LAYERS, N_CELLS)
    ).copy()
    recharge[:, :, 0] = 0.0  # the cell of particle 0 carries no recharge
    run = particles_run(scratch, tracks_frame(), fields={"budget_recharge": recharge})
    with warnings_as_errors() as caught:
        fig = particles.residence_times(run)
    assert not [w for w in caught if "non-positive" in str(w.message)]
    ax = fig.axes[0]
    # particle 0 weighs 0, particle 1 everything: the floor is half the smallest positive share
    assert ax.get_ylim()[0] == pytest.approx(0.5)
    assert ax.get_yscale() == "log"


def test_residence_times_draws_the_distribution_the_mean_the_median_and_the_law(run):
    fig = particles.residence_times(run)
    ax = fig.axes[0]
    assert ax.get_xlabel() == "Residence time of the water (years)"
    assert ax.get_ylabel() == "Share of the flux still in the aquifer"
    assert ax.get_yscale() == "log"
    step, law, mean_line, median_line = ax.lines
    factor = SHOWN["duration"].factor
    np.testing.assert_allclose(step.get_xdata(), [0.0, T1 * factor, T2 * factor])
    np.testing.assert_allclose(
        step.get_ydata(), [1.0, 1.0 - recharge_of(0) / (recharge_of(0) + recharge_of(2)), 0.0]
    )
    table = particles.residence_times_table(run)
    turnover = table.attrs["turnover_s"] * factor
    grid = np.linspace(0.0, T2 * factor, 200)
    np.testing.assert_allclose(law.get_xdata(), grid)
    np.testing.assert_allclose(law.get_ydata(), np.exp(-grid / turnover))
    assert mean_line.get_xdata()[0] == pytest.approx(table.attrs["mean_s"] * factor)
    assert median_line.get_xdata()[0] == pytest.approx(table.attrs["median_s"] * factor)
    labels = [label.get_text() for label in ax.get_legend().get_texts()]
    assert labels[0] == "particles (n = 2)"
    assert any(label.startswith("exponential") for label in labels)
    assert any(label.startswith("mean") for label in labels) and any(
        label.startswith("median") for label in labels
    )
    right = ax.get_title(loc="right")
    assert "1 of 4 still in the aquifer at the end, counted apart" in right
    assert "1 never moved" in right
    fig.canvas.draw()
    assert not ax.get_legend().get_window_extent().overlaps(ax.get_window_extent())


def test_every_option_of_the_figures_is_annotated_with_a_sentence():
    from typing import get_type_hints

    for figure in (particles.particle_tracks, particles.travel_time, particles.residence_times):
        hints = get_type_hints(figure, include_extras=True)
        for name, parameter in inspect.signature(figure).parameters.items():
            if parameter.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD:
                continue
            metadata = getattr(hints[name], "__metadata__", ())
            assert metadata and isinstance(metadata[0], str) and metadata[0], (
                f"{figure.__name__}.{name}"
            )


# -- the refusals -----------------------------------------------------------------------------


def test_a_run_without_particles_is_refused(scratch):
    run = make_run(scratch)
    with pytest.raises(DisplayError, match="has no particle_tracks") as error:
        particles.particle_tracks(run)
    assert error.value.code == "E700"


def test_an_unknown_transport_is_refused(run):
    with pytest.raises(DisplayError, match="no transport 'nope'") as error:
        particles.residence_times(run, transport="nope")
    assert error.value.code == "E701"


def test_several_transports_ask_for_one(scratch):
    run = particles_run(scratch, tracks_frame(), many_tracks_frame())
    with pytest.raises(DisplayError, match="name one with transport="):
        particles.travel_time(run)


def test_a_distribution_needs_two_particles_that_left(scratch):
    stuck = many_tracks_frame(3, "stuck")
    stuck["status"] = 10  # stopped at the stop time, still in the aquifer
    run = particles_run(scratch, stuck)
    with pytest.raises(DisplayError, match="fewer than two particles"):
        particles.residence_times(run, transport="stuck")


def test_no_moved_particle_no_path(scratch):
    still = tracks_frame("still")
    still["time"] = 0.0  # every particle stays at its release point
    run = particles_run(scratch, still)
    with pytest.raises(DisplayError, match="no particle of 'still' moved"):
        particles.particle_tracks(run, transport="still")
    with pytest.raises(DisplayError, match="no travel time to map"):
        particles.travel_time(run, transport="still")


class warnings_as_errors:
    """Collect the warnings of a block, to prove the log axis never gets a non-positive bound."""

    def __enter__(self):
        import warnings

        self._catch = warnings.catch_warnings(record=True)
        self.caught = self._catch.__enter__()
        warnings.simplefilter("always")
        return self.caught

    def __exit__(self, *exc):
        return self._catch.__exit__(*exc)


def test_the_paths_export_as_one_line_per_particle(scratch) -> None:
    """The last two never moved: one position, or the same one twice, is no line."""
    rows = _records("bw", 0, [0, 1, 2], [0.0, 1.0e6, 3.0e6], 5)
    rows += _records("bw", 1, [4], [0.0], 7)
    rows += _records("bw", 2, [4, 4], [0.0, 0.0], 7)
    run = particles_run(scratch, _frame(rows, "bw"))
    [path] = run.export("pathlines")
    lines = geopandas.read_file(path)
    assert path.suffix == ".gpkg"
    assert lines["particle"].tolist() == [0]
    assert lines["travel_time"].tolist() == [3.0e6]
    assert lines["status"].tolist() == [5]
    assert len(lines.geometry[0].coords) == 3


def shared_entry_frame(transport: str = "bw") -> pd.DataFrame:
    """A backward tracking: particles released in cells 0 and 1 both entered in cell 15, the one
    released in cell 2 entered in cell 8."""
    rows = []
    for particle, (start, end, span) in enumerate([(0, 15, T1), (1, 15, T2), (2, 8, T3)]):
        rows += _records(transport, particle, [start, end], [0.0, span], 5)
    return _frame(rows, transport)


def test_a_cell_entered_by_two_paths_counts_once_in_the_figure_and_the_annex(scratch):
    run = particles_run(scratch, shared_entry_frame(), direction="backward")
    table = particles.residence_times_table(run)
    half = recharge_of(15) / 2
    np.testing.assert_allclose(table["weight"], [half, half, recharge_of(8)])
    mean = (half * T1 + half * T2 + recharge_of(8) * T3) / (recharge_of(15) + recharge_of(8))
    assert table.attrs["mean_s"] == pytest.approx(mean)
    assert pathlines.residence_times(run).mean_s == pytest.approx(mean)
    paths = pathlines.paths(run)
    assert list(paths["start_cell"]) == [15, 15, 8]  # where the water enters
    assert list(paths["exit_cell"]) == [0, 1, 2]
    assert list(pathlines.endpoints(run, at="start")["cell"]) == [15, 15, 8]


def test_a_cell_that_seeps_lowers_the_flow_of_its_paths_and_of_the_law(scratch):
    drain = np.zeros((12, N_LAYERS, N_CELLS))
    drain[:, 0, 0] = -10.0  # cell 0 gives back far more than it receives
    run = particles_run(scratch, tracks_frame(), fields={"budget_drain": drain})
    table = particles.residence_times_table(run)
    assert table["weight"][0] == 0.0
    assert table.attrs["turnover_s"] == pytest.approx(PORE / (DOMAIN_FLOW - recharge_of(0)))
    assert table.attrs["mean_s"] == pytest.approx(T2)  # particle 0 carries no water
    assert pathlines.residence_times(run).mean_s == pytest.approx(T2)


def test_the_surface_excess_has_no_layer_and_is_taken_back_cell_by_cell(scratch):
    excess = np.zeros((12, N_CELLS))
    excess[:, 0] = -10.0
    run = particles_run(scratch, tracks_frame(), fields={"budget_surface_excess": excess})
    table = particles.residence_times_table(run)
    np.testing.assert_allclose(table["weight"], [0.0] + [recharge_of(c) for c in (2, 4, 6)])
