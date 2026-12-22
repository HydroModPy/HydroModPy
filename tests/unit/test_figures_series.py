"""The series of a run and their comparison with what was measured, on a hand-made run.

The run is `tests.unit.run_folders.make_run` completed with the tables and arrays a figure reads:
a catchment discharge, a lake stage and two piezometer heads in `timeseries`, the records of
the gauge, the piezometers and the lake, a recharge budget over the 12 months of 2002, and a
descent with a release that grows with time. Every expected number is worked out by hand from the
arrays of `run_folders`.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from hydromodpy.errors import ConfigError, DisplayError, NotFoundError, ResultsError
from hydromodpy.figures import comparison, timeseries
from hydromodpy.figures.quantities import MM_PER_DAY
from hydromodpy.figures.zones import zone_area
from hydromodpy.runs.run import Run
from hydromodpy.runs.score import outputs_of_run
from hydromodpy.runs.zarr_store import FolderStore
from tests.unit.run_folders import (
    N_CELLS,
    N_LAYERS,
    head_of,
    make_run,
    time_of,
)

RECHARGE_M_S = 1.0e-6  # m/s, the mean recharge written in the run attributes
VISIBLE_FLOW = 1.0e-3  # m3/s, the visible discharge of runs/network_options.py


def figures_run(root: Path) -> Run:
    """A sealed run with the series, records, budget and descent the figures read."""
    run = make_run(root)
    ends, bounds, _ = time_of()
    n = len(ends)
    store = FolderStore(
        run.path, run.run_id, n_cells=N_CELLS, n_layers=N_LAYERS, precision="exact", n_time=n
    )
    times = pd.to_datetime(ends, unit="s", utc=True)

    def rows(station, variable, values, unit):
        return pd.DataFrame(
            {
                "station_id": station,
                "variable": variable,
                "source": "model",
                "component": "",
                "timestep": np.arange(n),
                "time": times,
                "value": np.asarray(values, dtype=float),
                "unit": unit,
            }
        )

    discharge = 2.0 + 0.1 * np.arange(n)  # m3/s at the catchment
    for table in ("timeseries", "records", "budgets"):
        (run.path / "tables" / f"{table}.parquet").unlink()
    store.write_table(
        "timeseries",
        pd.concat(
            [
                rows("catchment", "discharge", discharge, "m3 s-1"),
                rows("lake:LAKE1", "stage", 20.0 + np.arange(n), "m"),
                rows("F4", "groundwater_level", 90.0 + np.arange(n), "m"),
                rows("F5", "groundwater_level", 80.0 + np.arange(n), "m"),
            ]
        ),
    )
    store.write_table(
        "records",
        pd.DataFrame(
            {
                "variable": [
                    "discharge",
                    "discharge",
                    "groundwater_level",
                    "groundwater_level",
                    "lake_level",
                ],
                "station_id": ["NANCON", "NANCON", "F4", "F5", "LAKE1"],
                "time": pd.to_datetime(
                    ["2002-01-15", "2002-03-15", "2002-02-15", "2002-02-15", "2002-02-15"],
                    utc=True,
                ),
                "value": [1.5, 2.5, 89.5, 79.5, 20.5],
                "unit": ["m3 s-1", "m3 s-1", "m", "m", "m"],
                "source": "observed",
                "x": [5.0, 5.0, 25.0, 25.0, 25.0],
                "y": [45.0, 45.0, 15.0, 35.0, 15.0],
            }
        ),
    )
    # one recharge row per month: flux_in = recharge * catchment area, so the rate is RECHARGE_M_S
    catchment_area = 100.0 * 10.0  # the ten cells of the basin
    store.write_table(
        "budgets",
        pd.DataFrame(
            {
                "timestep": np.arange(n),
                "zone_id": "catchment",
                "term": "budget_recharge",
                "flux_in": RECHARGE_M_S * catchment_area * (1.0 + np.arange(n)),
                "flux_out": np.zeros(n),
                "unit": "m3 s-1",
            }
        ),
    )
    # a release on the first 5 + t cells, above the seepage threshold, so cell f routes (k - f) * q
    release = np.where(np.arange(N_CELLS)[None, :] < (5 + np.arange(n))[:, None], VISIBLE_FLOW, 0.0)
    release[:, 16:] = np.nan
    store.write_field("groundwater_release", release)
    receiver = np.arange(N_CELLS) - 1
    receiver[0] = -1
    receiver[16:] = -1
    surface = 100.0 - np.arange(N_CELLS, dtype=float)
    surface[16:] = np.nan
    store.write_array(
        "descent_receiver",
        receiver,
        ("face",),
        {"outlet_face": 0, "adjacency": "shared_nodes", "long_name": "receiver", "units": "1"},
    )
    store.write_array("descent_surface", surface, ("face",), {"long_name": "surface", "units": "m"})
    basin = np.zeros(N_CELLS, dtype=bool)
    basin[:10] = True
    store.write_array(
        "descent_basin",
        basin,
        ("face",),
        {"basin_rule": "near_point", "long_name": "basin", "units": "1"},
    )
    store.root().attrs["mean_recharge_m_s"] = RECHARGE_M_S
    return run


def retimed_run(root: Path, start: str, end: str, step: str) -> Run:
    """The fixture run rewritten with another time window; the discharge and its record follow it."""
    from hydromodpy import time as time_module

    run = figures_run(root)
    axis = time_module.axis(start, end, step)
    ends = axis.ends.astype("datetime64[s]")
    n = len(ends)
    bounds = np.column_stack([np.concatenate([[axis.start], ends[:-1]]), ends]).astype("int64")
    store = FolderStore(
        run.path, run.run_id, n_cells=N_CELLS, n_layers=N_LAYERS, precision="exact", n_time=n
    )
    store.write_time(ends.astype("int64"), bounds, np.zeros(n, dtype=np.int8))
    for field in ("head", "water_table_altitude", "budget_recharge", "groundwater_release"):
        if field in store.root():  # the stored fields still carry the 12 steps of the fixture
            del store.root()[field]
    times = pd.to_datetime(ends.astype("int64"), unit="s", utc=True)
    discharge = 2.0 + 0.1 * np.arange(n)
    (run.path / "tables" / "timeseries.parquet").unlink()
    store.write_table(
        "timeseries",
        pd.DataFrame(
            {
                "station_id": ["catchment"] * n,
                "variable": ["discharge"] * n,
                "source": ["model"] * n,
                "component": [""] * n,
                "timestep": np.arange(n),
                "time": times,
                "value": discharge,
                "unit": ["m3 s-1"] * n,
            }
        ),
    )
    stamps = pd.date_range(start, periods=n, freq={"1 month": "MS", "1 year": "YS"}.get(step, "D"))
    (run.path / "tables" / "records.parquet").unlink()
    store.write_table(
        "records",
        pd.DataFrame(
            {
                "variable": ["discharge"] * n,
                "station_id": ["NANCON"] * n,
                "time": stamps.tz_localize("UTC"),
                "value": 1.5 + 0.05 * np.arange(n),
                "unit": ["m3 s-1"] * n,
                "source": ["observed"] * n,
                "x": [5.0] * n,
                "y": [45.0] * n,
            }
        ),
    )
    return run


@pytest.fixture(scope="module")
def run(tmp_path_factory) -> Run:
    root = tmp_path_factory.mktemp("figures")
    return figures_run(root)


DISCHARGE = 2.0 + 0.1 * np.arange(12)


# -- the tables of the series -----------------------------------------------------------------


def test_series_table_of_a_station(run):
    table = timeseries.series_table(run, "discharge", "catchment")
    assert list(table.columns) == ["start", "end", "catchment", "observed:catchment"]
    np.testing.assert_allclose(table["catchment"], DISCHARGE)
    # the record holds 1.5 in January and 2.5 in March, so the steps of those months carry them
    observed = table["observed:catchment"].to_numpy()
    # a sample stands for its own interval, so January holds until mid-March
    np.testing.assert_allclose(observed[:4], [1.5, 1.5, 2.5, 2.5])
    assert np.isnan(observed[4:]).all()


def test_series_table_of_the_catchment_without_station_shows_the_record_of_the_gauge(run):
    table = timeseries.series_table(run, "discharge")
    assert "observed:catchment" in table.columns
    np.testing.assert_allclose(table["observed:catchment"].to_numpy()[:4], [1.5, 1.5, 2.5, 2.5])


def test_series_table_of_several_stations(run):
    table = timeseries.series_table(run, "groundwater_level", ["F4", "F5"])
    assert list(table.columns) == ["start", "end", "F4", "observed:F4", "F5", "observed:F5"]
    np.testing.assert_allclose(table["F4"], 90.0 + np.arange(12))
    np.testing.assert_allclose(table["F5"], 80.0 + np.arange(12))


def test_series_table_of_a_lake_shows_the_record_of_the_lake(run):
    table = timeseries.series_table(run, "stage", "lake:LAKE1")
    assert "observed:lake:LAKE1" in table.columns
    np.testing.assert_allclose(table["observed:lake:LAKE1"].to_numpy()[:2], [20.5, 20.5])


def test_series_table_of_a_field_over_the_catchment_draws_no_record(run):
    table = timeseries.series_table(run, "head")
    assert list(table.columns) == ["start", "end", "head"]
    head = head_of()
    fraction = np.where(np.arange(N_CELLS) < 10, 1.0, 0.0)  # the basin of the run
    weights = 100.0 * fraction  # cell_area is 100 m2 everywhere
    expected = np.nansum(head * weights[None, None, :], axis=(1, 2)) / (N_LAYERS * weights.sum())
    assert table["head"].unique().size == 1  # the head does not vary in time in this run
    np.testing.assert_allclose(table["head"], expected[0])


def test_series_table_of_a_field_at_a_station_reads_the_cell_the_score_reads(run):
    table = timeseries.series_table(run, "head", "F4")
    assert list(table.columns) == ["start", "end", "F4", "observed:F4"]
    np.testing.assert_allclose(table["F4"], head_of()[0, 0, 14])  # the cell of the piezometer
    assert table["observed:F4"].max() == pytest.approx(89.5)  # its record


def test_series_table_refuses_a_station_the_field_has_not(run):
    with pytest.raises(NotFoundError, match="no station NOPE, it has NANCON, F4"):
        timeseries.series_table(run, "head", "NOPE")
    with pytest.raises(NotFoundError, match="no station NOPE"):
        timeseries.series_table(run, "water_table_depth", "NOPE")


def test_series_table_of_a_flow_field_is_summed(run):
    table = timeseries.series_table(run, "budget_recharge")
    # (f + 1) * 2**-20 m3/s per cell and layer, summed over 3 layers and the catchment cells
    fraction = np.where(np.arange(N_CELLS) < 10, 1.0, 0.0)  # the basin of the run
    expected = 3.0 * float(np.sum((np.arange(N_CELLS) + 1.0) * 2.0**-20 * fraction))
    np.testing.assert_allclose(table["budget_recharge"], expected)


def test_series_table_inside_a_period(run):
    table = timeseries.series_table(
        run, "discharge", "catchment", period=("2002-03-01", "2002-05-31")
    )
    assert len(table) == 3  # March, April, May
    np.testing.assert_allclose(table["catchment"], DISCHARGE[2:5])


@pytest.mark.parametrize(
    "period, error, message, code",
    [
        (("2100-01-01", "2101-01-01"), DisplayError, "no step of demo falls between", "E700"),
        (("abc", "2101-01-01"), ConfigError, "is not a date", "E101"),
        (("2002-06-01", "2002-01-01"), ConfigError, "exchange them", "E101"),
        (("2002-01-01",), DisplayError, "period takes two days", "E700"),
    ],
)
def test_series_table_refuses_a_bad_period(run, period, error, message, code):
    with pytest.raises(error, match=message) as caught:
        timeseries.series_table(run, "discharge", period=period)
    assert caught.value.code == code


def test_series_table_refuses_an_empty_station_list(run):
    with pytest.raises(DisplayError, match="got none"):
        timeseries.series_table(run, "discharge", station=[])


def test_comparison_figures_refuse_a_bad_date_the_same_way(run):
    with pytest.raises(ConfigError, match="is not a date") as caught:
        comparison.residuals(run, period=("abc", "2101-01-01"))
    assert caught.value.code == "E101"


def test_series_refuses_a_field_without_a_value_per_cell(run, tmp_path):
    other = figures_run(tmp_path / "conn")
    store = FolderStore(
        other.path, other.run_id, n_cells=N_CELLS, n_layers=N_LAYERS, precision="exact", n_time=12
    )
    store.write_array("connection_flow", np.zeros((12, 5)), ("time", "connection"))
    with pytest.raises(DisplayError, match="no value per cell"):
        timeseries.series_table(other, "connection_flow")


def test_series_table_refuses_an_unknown_station(run):
    with pytest.raises(NotFoundError, match="no discharge at nowhere"):
        timeseries.series_table(run, "discharge", "nowhere")


def test_a_record_outside_the_run_leaves_the_simulated_curve_alone(run, tmp_path):
    moved = figures_run(tmp_path / "moved")
    store = FolderStore(
        moved.path, moved.run_id, n_cells=N_CELLS, n_layers=N_LAYERS, precision="exact"
    )
    frame = moved.table("records")
    frame["time"] = frame["time"] - pd.DateOffset(years=50)
    (moved.path / "tables" / "records.parquet").unlink()
    store.write_table("records", frame)
    fig = timeseries.series(moved, "discharge")
    assert fig.axes[0].get_legend_handles_labels()[1] == ["simulated"]
    assert "observed" not in timeseries.hydrograph_table(moved).columns
    fig = timeseries.hydrograph(moved)
    assert fig.axes[1].get_legend_handles_labels()[1] == ["simulated"]
    assert fig.axes[1].get_title(loc="right") == ""  # no scores without a record


# -- the figures of the series ----------------------------------------------------------------


def test_series_draws_one_panel_per_station(run):
    fig = timeseries.series(run, "groundwater_level", station=["F4", "F5"])
    assert len(fig.axes) == 2
    assert fig.axes[0].get_ylabel() == timeseries.shown("groundwater_level").title
    assert fig.axes[0].get_title(loc="right") == "F4"
    assert fig.axes[1].get_title(loc="right") == "F5"


def test_series_draws_the_record(run):
    fig = timeseries.series(run, "discharge", station="catchment")
    dots = [line for line in fig.axes[0].lines if line.get_label() == "observed"]
    assert len(dots) == 1
    assert dots[0].get_ydata()[0] == pytest.approx(1.5)


def test_series_shows_a_flow_field_in_mm_day_over_the_area_of_the_zone(run):
    fig = timeseries.series(run, "budget_recharge")
    ax = fig.axes[0]
    assert ax.get_ylabel() == timeseries.shown("budget_recharge").title
    table = timeseries.series_table(run, "budget_recharge")
    drawn = np.asarray(ax.patches[0].get_data().values)
    np.testing.assert_allclose(
        drawn, table["budget_recharge"].to_numpy() / zone_area(run) * MM_PER_DAY
    )


def test_series_refuses_an_unknown_variable(run):
    with pytest.raises(DisplayError, match="no variable 'nope'"):
        timeseries.series(run, "nope")


def test_series_refuses_a_run_with_one_steady_period(run, tmp_path):
    steady = make_run(tmp_path, "steady_series")
    store = FolderStore(
        steady.path, steady.run_id, n_cells=N_CELLS, n_layers=N_LAYERS, precision="exact"
    )
    store.root()["period_steady"][:] = 1  # a steady run: one period over the whole window
    with pytest.raises(DisplayError, match="one steady period.*budgets"):
        timeseries.series(steady, "discharge")


def test_network_expansion_table(run):
    table = timeseries.network_expansion_table(run)
    # cells 0..4 + t flow (each routes at least the visible discharge), the catchment is 0..9
    expected = np.minimum(5.0 + np.arange(12), 10.0) / 10.0
    np.testing.assert_allclose(table["share"], expected)


def test_network_expansion_draws_the_share_above_the_discharge_and_its_record(run):
    fig = timeseries.network_expansion(run)
    assert len(fig.axes) == 2
    assert "% of the catchment" in fig.axes[0].get_ylabel()
    assert fig.axes[1].get_ylabel() == timeseries.shown("discharge").title
    assert fig.axes[1].get_legend_handles_labels()[1] == ["simulated", "observed"]


def test_network_expansion_takes_one_station(run):
    with pytest.raises(DisplayError, match="takes one station"):
        timeseries.network_expansion(run, station=["catchment", "catchment"])


def test_hydrograph_table(run):
    table = timeseries.hydrograph_table(run)
    np.testing.assert_allclose(table["discharge"], DISCHARGE)
    # recharge = flux_in / catchment area = RECHARGE_M_S * (t + 1)
    np.testing.assert_allclose(table["recharge"], RECHARGE_M_S * (1.0 + np.arange(12)))
    assert table["observed"].to_numpy()[0] == pytest.approx(1.5)


def test_hydrograph_writes_pbias_in_percent_and_the_scores(run):
    fig = timeseries.hydrograph(run)
    assert len(fig.axes) == 2
    written = fig.axes[1].get_title(loc="right")
    assert "PBIAS" in written and "%" in written
    assert_scores_written(written, run, "discharge")


def test_hydrograph_refuses_an_unknown_station(run):
    with pytest.raises(NotFoundError, match="at which station"):
        timeseries.hydrograph(run, station="NOPE")


def test_hydrograph_refuses_a_run_with_one_steady_period(run, tmp_path):
    steady = make_run(tmp_path, "steady")
    store = FolderStore(
        steady.path, steady.run_id, n_cells=N_CELLS, n_layers=N_LAYERS, precision="exact"
    )
    store.root()["period_steady"][:] = 1  # a steady run: one period over the whole window
    with pytest.raises(DisplayError, match="one steady period.*budgets"):
        timeseries.hydrograph(steady)


def test_hydrograph_of_a_run_without_dates_draws_days(run, tmp_path):
    undated = figures_run(tmp_path / "undated")
    store = FolderStore(
        undated.path, undated.run_id, n_cells=N_CELLS, n_layers=N_LAYERS, precision="exact"
    )
    store.root().attrs["dated"] = 0
    table = timeseries.hydrograph_table(undated)
    assert not table.attrs["dated"]
    assert "observed" not in table.columns  # no record can be put on steps without dates
    assert table["start"].dtype.kind == "f" and table["start"].iloc[-1] == pytest.approx(334.0)
    fig = timeseries.hydrograph(undated)
    assert fig.axes[1].get_xlabel() == "day of the run"


def test_an_undated_run_has_no_dates_in_its_outputs_and_refuses_a_dated_record(run, tmp_path):
    undated = figures_run(tmp_path / "undated_score")
    store = FolderStore(
        undated.path, undated.run_id, n_cells=N_CELLS, n_layers=N_LAYERS, precision="exact"
    )
    store.root().attrs["dated"] = 0
    outputs = outputs_of_run(undated)
    assert outputs.starts is None and outputs.ends is None
    observed = pd.Series([1.0], pd.DatetimeIndex(["2002-06-15"]))
    with pytest.raises(ResultsError, match="no dates"):
        undated.score("discharge", observed=observed)


# -- the pairs ---------------------------------------------------------------------------------


def test_pairs_of_reads_what_the_score_reads(run):
    found = comparison.pairs_of(run, "discharge", station="NANCON")
    # a named gauge without coordinates is scored on the discharge of the catchment
    np.testing.assert_allclose(found.pairs.simulated, DISCHARGE[:4])
    np.testing.assert_allclose(found.pairs.observed, [1.5, 1.5, 2.5, 2.5])
    assert found.kept.tolist() == [True] * 4 + [False] * 8
    assert comparison.scores_of(found) == {
        name: pytest.approx(run.score("discharge", name, "NANCON")) for name in timeseries.SCORES
    }


def test_pairs_of_at_the_catchment_takes_the_record_of_the_gauge(run):
    found = comparison.pairs_of(run, "discharge", station="catchment")
    np.testing.assert_allclose(found.pairs.simulated, DISCHARGE[:4])
    np.testing.assert_allclose(found.pairs.observed, [1.5, 1.5, 2.5, 2.5])


def test_pairs_of_a_head_at_a_piezometer(run):
    found = comparison.pairs_of(run, "head", station="F4")
    np.testing.assert_allclose(found.pairs.simulated, head_of()[0, 0, 14])  # first layer, face 14
    assert found.pairs.observed[0] == pytest.approx(89.5)  # the record of February


def test_pairs_of_a_stage_at_a_lake(run):
    found = comparison.pairs_of(run, "stage", station="lake:LAKE1")
    # the single sample of mid-February is the nearest one of the two steps around it
    np.testing.assert_allclose(found.pairs.simulated, [20.0, 21.0])
    np.testing.assert_allclose(found.pairs.observed, [20.5, 20.5])


def test_pairs_of_refuses_a_variable_without_record(run):
    with pytest.raises(NotFoundError, match="no record of well_flow"):
        comparison.pairs_of(run, "well_flow", station="catchment")


def test_options_class_reads_every_figure_of_the_two_families(monkeypatch):
    from hydromodpy.figures import request

    every = {**timeseries.FIGURES, **comparison.FIGURES}
    monkeypatch.setattr(request, "FIGURES", every)
    request.options_class.cache_clear()
    for name in every:
        model = request.options_class(name)
        for option, field in model.model_fields.items():
            assert field.description, f"{name}.{option} has no sentence"
            assert "Series" not in str(field.annotation)  # a TOML cannot give a series
    assert set(request.catalogue()["figure"]) == set(every)


# -- the comparison figures --------------------------------------------------------------------


def test_residuals_breaks_the_line_at_the_periods_without_a_pair(run):
    fig = comparison.residuals(run, "discharge", station="NANCON")
    assert len(fig.axes) == 2
    line = fig.axes[0].lines[0]
    assert line.get_xdata().size == 12  # one point per step, NaN where there is no pair
    np.testing.assert_allclose(line.get_ydata()[:4], DISCHARGE[:4] - [1.5, 1.5, 2.5, 2.5])
    assert np.isnan(line.get_ydata()[4:]).all()
    assert_scores_written(fig.axes[0].get_title(loc="right"), run, "discharge", "NANCON")
    assert fig.axes[1].get_ylabel() == "Share (%)"


def test_observed_against_simulated_draws_the_one_to_one_line(run):
    fig = comparison.observed_against_simulated(run, "discharge", station="NANCON")
    assert len(fig.axes) == 1
    ax = fig.axes[0]
    np.testing.assert_allclose(ax.lines[0].get_xdata(), [1.5, 1.5, 2.5, 2.5])
    np.testing.assert_allclose(ax.lines[0].get_ydata(), DISCHARGE[:4])
    assert len([line for line in ax.lines if line.get_label() == "1:1"]) == 1
    assert_scores_written(ax.get_title(loc="right"), run, "discharge", "NANCON")


def test_duration_curve_sorts_both_series_on_a_log_axis(run):
    fig = comparison.duration_curve(run, "discharge", station="NANCON")
    ax = fig.axes[0]
    assert ax.get_yscale() == "log"
    simulated, observed = ax.lines[0], ax.lines[1]
    np.testing.assert_allclose(simulated.get_ydata(), np.sort(DISCHARGE[:4])[::-1])
    np.testing.assert_allclose(observed.get_ydata(), [2.5, 2.5, 1.5, 1.5])
    assert simulated.get_xdata()[0] == pytest.approx(25.0)  # one step out of four


def test_months_draws_the_regime_of_each_month_without_a_band_for_one_year(run):
    fig = comparison.months(run, "discharge", station="NANCON")
    ax = fig.axes[0]
    means = ax.lines[0].get_ydata()
    np.testing.assert_allclose(means[:4], DISCHARGE[:4])  # only the steps with a record
    assert np.isnan(means[4:]).all()
    assert len(ax.collections) == 0  # one year: no band between the years
    assert [tick.get_text() for tick in ax.get_xticklabels()] == [
        "Jan",
        "Feb",
        "Mar",
        "Apr",
        "May",
        "Jun",
        "Jul",
        "Aug",
        "Sep",
        "Oct",
        "Nov",
        "Dec",
    ]


def test_months_averages_each_month_of_each_year_then_bands_the_years(tmp_path):
    # two years of daily steps: the band is the spread between the yearly monthly means,
    # not between the daily steps of the month
    run24 = retimed_run(tmp_path / "run24", "2002-01-01", "2003-12-31", "1 day")
    fig = comparison.months(run24, "discharge")
    ax = fig.axes[0]
    n = 731  # the days of 2002 and 2003
    discharge = 2.0 + 0.1 * np.arange(n)
    steps = pd.date_range("2002-01-01", periods=n, freq="D")
    monthly = pd.Series(discharge, index=steps).groupby([steps.year, steps.month]).mean()
    np.testing.assert_allclose(
        ax.lines[0].get_ydata(),
        [monthly.loc[[(y, m) for y in (2002, 2003)]].mean() for m in range(1, 13)],
    )
    band = ax.collections[0].get_paths()[0].vertices
    for month in range(1, 13):
        yearly = monthly.loc[[(y, month) for y in (2002, 2003)]]
        heights = band[band[:, 0] == month][:, 1]
        assert heights.min() == pytest.approx(yearly.min())  # the lowest year
        assert heights.max() == pytest.approx(yearly.max())  # the highest year


def test_months_refuses_steps_longer_than_a_month(tmp_path):
    run_year = retimed_run(tmp_path / "run_year", "2002-01-01", "2004-12-31", "1 year")
    with pytest.raises(DisplayError, match="longer than the 31 days"):
        comparison.months(run_year, "discharge")


def test_months_refuses_a_run_without_dates(run, tmp_path):
    undated = figures_run(tmp_path / "undated_months")
    store = FolderStore(
        undated.path, undated.run_id, n_cells=N_CELLS, n_layers=N_LAYERS, precision="exact"
    )
    store.root().attrs["dated"] = 0
    with pytest.raises(DisplayError, match="no dates, so it has no months"):
        comparison.months(undated, "discharge")


def test_distribution_of_a_series_over_time(run):
    fig = comparison.distribution(run, "discharge", station="catchment")
    ax = fig.axes[0]
    assert ax.get_ylabel() == "Share (%)"
    assert len(ax.patches) > 0  # the histogram
    fig = comparison.distribution(run, "discharge", station="catchment", cumulative=True)
    line = fig.axes[0].lines[0]
    np.testing.assert_allclose(line.get_ydata(), np.sort(DISCHARGE)[::-1])
    assert line.get_xdata()[0] == pytest.approx(100.0 / 12)
    assert fig.axes[0].get_xlabel() == "Exceedance (% of the weight)"


def test_distribution_draws_the_observed_as_outlines(run):
    fig = comparison.distribution(run, "discharge", station="catchment", observed=True)
    ax = fig.axes[0]
    assert ax.get_legend_handles_labels()[1] == ["simulated", "observed"]
    assert any(patch.get_fill() for patch in ax.patches)  # the simulated bars
    assert any(not patch.get_fill() for patch in ax.patches)  # the observed are outlines


def test_distribution_takes_one_station(run):
    with pytest.raises(DisplayError, match="takes one station"):
        comparison.distribution(run, "discharge", station=["catchment", "catchment"])


def test_distribution_of_a_field_over_the_cells(run):
    fig = comparison.distribution(run, "head")
    values = head_of()[-1, 0, :16]  # one value per active cell, first layer at the last period
    heights = sorted(patch.get_height() for patch in fig.axes[0].patches)
    assert sum(heights) == pytest.approx(100.0)
    assert len(fig.axes[0].patches) > 0


def scores_written(text: str) -> dict[str, float]:
    """The scores of a title of the form `NSE 0.88   KGE 0.90   PBIAS -3.21 %`."""
    words = text.replace("%", "").split()
    return {
        name.lower(): float(value) for name, value in zip(words[0::2], words[1::2], strict=True)
    }


def assert_scores_written(text: str, run: Run, variable: str, station: str | None = None) -> None:
    """The scores written on a figure are the ones `run.score` gives, to the printed digit."""
    written = scores_written(text)
    assert set(written) == set(timeseries.SCORES)
    for name, value in written.items():
        assert value == pytest.approx(run.score(variable, name, station), abs=0.005 + 1e-12)


def test_a_field_without_a_record_is_drawn_at_a_station(run):
    table = timeseries.series_table(run, "groundwater_release", "F4")
    assert list(table.columns) == ["start", "end", "F4"]
    # the cell 14 releases from the month where 5 + t goes past it, over its 100 m2
    drawn = timeseries.series(run, "groundwater_release", station="F4").axes[0].patches[0]
    np.testing.assert_allclose(
        drawn.get_data().values, table["F4"] / 100.0 * MM_PER_DAY, rtol=1e-12
    )
    assert table["F4"].iloc[-1] == pytest.approx(VISIBLE_FLOW)


def test_a_catchment_with_two_gauges_is_drawn_alone_or_with_the_one_named(tmp_path):
    two = figures_run(tmp_path / "two")
    records = two.table("records")
    inner = records[records["station_id"] == "NANCON"].assign(station_id="INNER")
    inner["value"] *= 0.5
    (two.path / "tables" / "records.parquet").unlink()
    store = FolderStore(
        two.path, two.run_id, n_cells=N_CELLS, n_layers=N_LAYERS, precision="exact", n_time=12
    )
    store.write_table(
        "records", pd.concat([records, inner]).drop(columns="run_id", errors="ignore")
    )
    alone = timeseries.series_table(two, "discharge")
    assert list(alone.columns) == ["start", "end", "catchment"]
    named = timeseries.series_table(two, "discharge", "INNER")
    np.testing.assert_allclose(named["INNER"], DISCHARGE)
    assert sorted(named["observed:INNER"].dropna().unique()) == pytest.approx([0.75, 1.25])
    labels = timeseries.hydrograph(two, station="INNER").axes[1].get_legend_handles_labels()[1]
    assert labels == ["simulated at the outlet", "observed at INNER"]
    with pytest.raises(NotFoundError, match="it has it at catchment, INNER, NANCON"):
        timeseries.series_table(two, "discharge", "NOPE")


def test_the_two_histograms_hold_the_same_steps(run):
    ax = comparison.distribution(
        run, "discharge", station="catchment", observed=True, cumulative=True
    ).axes[0]
    simulated, observed = ax.lines
    assert len(simulated.get_ydata()) == len(observed.get_ydata()) < 12


def test_a_field_is_not_drawn_with_the_options_of_a_series(run):
    for given in ({"station": "F4"}, {"observed": True}):
        with pytest.raises(DisplayError, match="station and observed go with a series"):
            comparison.distribution(run, "head", **given)


def test_a_gauge_without_its_own_series_is_said_compared_with_the_outlet(run):
    def legend(figure):
        return figure.axes[0].get_legend_handles_labels()[1]

    assert legend(timeseries.series(run, "discharge", station="NANCON"))[0] == (
        "simulated at the outlet"
    )
    assert legend(timeseries.series(run, "discharge"))[0] == "simulated"
    residual = comparison.residuals(run, station="NANCON")
    assert legend(residual) == ["simulated at the outlet - observed"]
    assert "simulated at the outlet" in legend(comparison.duration_curve(run, station="NANCON"))
