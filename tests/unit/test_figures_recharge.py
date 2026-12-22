"""The recharge estimates of a run, on a hand-made report in `provenance.json`.

The run is `tests.unit.run_folders.make_run` whose provenance holds the `recharge_estimates` report
a run with `[model.recharge_estimates]` writes: yearly rows for two water-table fluctuation
piezometers and two weather formulas and the run, monthly rows for the weather, one soil law and
the run over January, February and June only (the months in between are gaps), and the
`water_balance` rows of a soil run with a gauge. Every expected number is in m (the report writes
mm), worked out by hand.
"""

from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from hydromodpy.errors import DisplayError
from hydromodpy.figures import recharge
from hydromodpy.runs.run import Run
from tests.unit.run_folders import make_run


def row(method, quantity, value, *, year=None, month=None, station=None, unit="mm"):
    return {
        "method": method,
        "station": station,
        "year": year,
        "month": month,
        "quantity": quantity,
        "value": value,
        "unit": unit,
    }


ROWS = [
    # two piezometers of the water-table fluctuation: one row per station
    row("wtf", "recharge", 100.0, year=2000, station="P1"),
    row("wtf", "recharge", 120.0, year=2001, station="P1"),
    row("wtf", "recharge", 400.0, year=2000, station="P2"),
    row("wtf", "recharge", 500.0, year=2001, station="P2"),
    row("turc", "effective_rainfall", 300.0, year=2000),
    row("turc", "effective_rainfall", 340.0, year=2001),
    row("guttman_zuckerman", "recharge", 280.0, year=2000),
    row("guttman_zuckerman", "recharge", 320.0, year=2001),
    row("run", "recharge", 250.0, year=2000),
    row("run", "recharge", 270.0, year=2001),
    row("wallingford", "baseflow_index", 0.6, year=2000, unit="-"),
    row("closing_factor", "factor", 0.72, unit="-"),
    # monthly rows over January, February and June only
    row("input", "precipitation", 80.0, year=2000, month=1),
    row("input", "precipitation", 60.0, year=2000, month=2),
    row("input", "precipitation", 90.0, year=2000, month=6),
    row("input", "pet", 20.0, year=2000, month=1),
    row("input", "pet", 25.0, year=2000, month=2),
    row("input", "pet", 30.0, year=2000, month=6),
    row("fao56", "recharge", 10.0, year=2000, month=1),
    row("fao56", "recharge", 5.0, year=2000, month=2),
    row("fao56", "recharge", 8.0, year=2000, month=6),
    row("fao56", "runoff", 30.0, year=2000, month=1),
    row("fao56", "runoff", 20.0, year=2000, month=2),
    row("fao56", "runoff", 40.0, year=2000, month=6),
    row("run", "recharge", 12.0, year=2000, month=1),
    row("run", "recharge", 6.0, year=2000, month=2),
    row("run", "recharge", 9.0, year=2000, month=6),
    row("water_balance", "rain_minus_etr", 60.0, year=2000, month=1),
    row("water_balance", "gauged_discharge", 15.0, year=2000, month=1),
    row("water_balance", "rain_minus_etr", 40.0, year=2000, month=2),
    row("water_balance", "gauged_discharge", 12.0, year=2000, month=2),
]


def with_report(root, rows) -> Run:
    """A sealed run whose provenance holds the given `recharge_estimates` rows."""
    run = make_run(root)
    path = run.path / "provenance.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["reports"] = {"recharge_estimates": {"rows": rows, "skipped": {}}}
    path.write_text(json.dumps(document), encoding="utf-8")
    return run


@pytest.fixture(scope="module")
def run(tmp_path_factory) -> Run:
    return with_report(tmp_path_factory.mktemp("recharge"), ROWS)


def test_estimates_table_gives_one_row_per_method_and_station(run):
    table = recharge.recharge_estimates_table(run)
    assert list(table.columns) == [
        "method",
        "station",
        "quantity",
        "mean",
        "lowest",
        "highest",
        "years",
    ]
    assert list(zip(table["method"], table["station"])) == [
        ("wtf", "P1"),
        ("wtf", "P2"),
        ("turc", ""),
        ("guttman_zuckerman", ""),
        ("run", ""),
    ]  # the run last
    p1 = table[(table["method"] == "wtf") & (table["station"] == "P1")].iloc[0]
    np.testing.assert_allclose([p1["mean"], p1["lowest"], p1["highest"]], [0.11, 0.10, 0.12])
    assert p1["years"] == 2
    p2 = table[(table["method"] == "wtf") & (table["station"] == "P2")].iloc[0]
    np.testing.assert_allclose([p2["mean"], p2["lowest"], p2["highest"]], [0.45, 0.40, 0.50])
    turc = table[table["method"] == "turc"].iloc[0]
    assert turc["quantity"] == "effective_rainfall"
    np.testing.assert_allclose([turc["mean"], turc["lowest"], turc["highest"]], [0.32, 0.30, 0.34])
    own = table[table["method"] == "run"].iloc[0]
    np.testing.assert_allclose([own["mean"], own["lowest"], own["highest"]], [0.26, 0.25, 0.27])
    # the ratios of the report (baseflow index, factor) are no yearly recharge
    assert "wallingford" not in set(table["method"]) and "closing_factor" not in set(
        table["method"]
    )


def test_signals_table_holds_a_gap_for_a_month_without_a_row(run):
    table = recharge.recharge_signals_table(run)
    assert list(table.columns) == ["date", "method", "quantity", "value", "mean_month"]
    rain = table[(table["method"] == "input") & (table["quantity"] == "precipitation")]
    assert len(rain) == 6  # January to June, continuous
    np.testing.assert_allclose(
        rain["value"], [0.080, 0.060, np.nan, np.nan, np.nan, 0.090], equal_nan=True
    )  # m/month, gaps in March to May
    fao = table[(table["method"] == "fao56") & (table["quantity"] == "recharge")]
    np.testing.assert_allclose(
        fao["value"], [0.010, 0.005, np.nan, np.nan, np.nan, 0.008], equal_nan=True
    )
    np.testing.assert_allclose(
        fao["mean_month"].to_numpy()[:2], [0.010, 0.005]
    )  # January averages its one value


def test_water_balance_loop_table(run):
    table = recharge.water_balance_loop_table(run)
    assert list(table.columns) == ["year", "month", "rain_minus_etr", "gauged_discharge"]
    assert len(table) == 2
    first = table[(table["year"] == 2000) & (table["month"] == 1)].iloc[0]
    np.testing.assert_allclose([first["rain_minus_etr"], first["gauged_discharge"]], [0.060, 0.015])


def test_estimates_figure_draws_the_mean_and_the_range_of_each_method(run):
    fig = recharge.recharge_estimates(run)
    assert len(fig.axes) == 1
    ax = fig.axes[0]
    assert "mm year" in ax.get_ylabel()
    labels = [tick.get_text() for tick in ax.get_xticklabels()]
    assert labels[0] == "wtf\nP1" and labels[1] == "wtf\nP2"
    assert "(effective rain)" in labels[2]
    assert labels[-1] == "run"
    dashed = [line for line in ax.lines if line.get_linestyle() == "--"]
    assert len(dashed) == 1 and dashed[0].get_ydata()[0] == pytest.approx(
        260.0
    )  # the mean of the run


def test_signals_figure_draws_weather_recharge_and_runoff_with_gaps(run):
    fig = recharge.recharge_signals(run)
    assert len(fig.axes) == 3
    weather, rech, runoff = fig.axes
    assert [handle.get_label() for handle in weather.get_legend_handles_labels()[0]] == [
        "rain",
        "ETP",
    ]
    # the steps of the weather run month by month: an edge falls inside the gap, so February
    # does not stretch to June
    edges = weather.patches[0].get_path().vertices[:, 0]
    feb, jun = np.datetime64("2000-02-01"), np.datetime64("2000-06-01")
    assert ((edges > feb.astype(int)) & (edges < jun.astype(int))).any()
    fao = [line for line in rech.lines if line.get_label() == "fao56"]
    assert len(fao) == 1
    assert fao[0].get_xdata()[0] == np.datetime64("2000-01-16T12")  # the middle of its month
    y = fao[0].get_ydata()
    assert (
        len(y) == 6 and np.isnan(y[2]) and np.isnan(y[4]) and y[5] == 8.0
    )  # the gap breaks the line
    assert "Recharge" in rech.get_ylabel() and "Runoff" in runoff.get_ylabel()


def test_signals_figure_leaves_the_runoff_panel_out_when_every_value_is_zero(tmp_path):
    zero_runoff = [
        r
        if r["quantity"] != "runoff"
        else row(r["method"], r["quantity"], 0.0, year=r["year"], month=r["month"])
        for r in ROWS
    ]
    fig = recharge.recharge_signals(with_report(tmp_path / "zero_runoff", zero_runoff))
    assert len(fig.axes) == 2  # weather and recharge, no empty runoff panel
    assert "Runoff" not in {ax.get_ylabel() for ax in fig.axes}


def test_water_balance_loop_figure_draws_the_months_and_the_loop(run):
    fig = recharge.water_balance_loop(run)
    assert len(fig.axes) == 1
    ax = fig.axes[0]
    assert len(ax.collections[0].get_offsets()) == 2  # one dot per month
    loop = ax.lines[0]
    np.testing.assert_allclose(loop.get_xdata()[0], loop.get_xdata()[-1])  # the loop is closed
    one_to_one = [line for line in ax.lines if line.get_linestyle() == ":"]
    assert len(one_to_one) == 1
    assert "Gauged discharge" in ax.get_xlabel()


def test_a_run_without_a_report_is_refused(tmp_path):
    plain = make_run(tmp_path / "plain")
    with pytest.raises(DisplayError, match="no recharge_estimates report"):
        recharge.recharge_estimates_table(plain)


def test_a_report_without_monthly_rows_is_refused(tmp_path):
    yearly_only = with_report(tmp_path / "yearly", ROWS[:12])
    with pytest.raises(DisplayError, match="no monthly estimate"):
        recharge.recharge_signals_table(yearly_only)


def test_a_report_without_water_balance_rows_is_refused(tmp_path):
    no_balance = with_report(
        tmp_path / "no_balance", [r for r in ROWS if r["method"] != "water_balance"]
    )
    with pytest.raises(DisplayError, match="no water_balance row"):
        recharge.water_balance_loop_table(no_balance)


def test_a_water_balance_without_both_quantities_is_refused_in_one_line(tmp_path):
    only_rain = [
        r
        for r in ROWS
        if not (r["method"] == "water_balance" and r["quantity"] == "gauged_discharge")
    ]
    run = with_report(tmp_path / "only_rain", only_rain)
    with pytest.raises(DisplayError, match="rain_minus_etr and gauged_discharge") as err:
        recharge.water_balance_loop_table(run)
    assert err.value.code == "E700"
    assert "\n" not in str(err.value)
