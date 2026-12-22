"""The figures of a campaign result table, on a hand-made table and hand-made runs.

The table has one row per case per site: two cases share the site "a", so the map asks for one.
One row holds no K, one no score, one names a run folder that is not there. The runs are
`tests.unit.run_folders.make_run` completed with a discharge series at the catchment, stamped at
the end of each monthly step, and a daily record on the first run: January reads 1, February 3 and
March 5, except 2002-03-01 which reads 9. The measure drawn on a step is the mean of the record
over it, so 2002-02-01 draws 1 and 2002-03-01 draws 3, not the 9 of the stamp.
"""

from __future__ import annotations

from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
from matplotlib.collections import PathCollection
from shapely.geometry import box

from hydromodpy.errors import DisplayError
from hydromodpy.figures import sites as figures
from hydromodpy.runs.run import open as open_run
from hydromodpy.runs.zarr_store import FolderStore
from tests.unit.run_folders import N_CELLS, N_LAYERS, make_run

ENDS = pd.date_range("2002-02-01", periods=12, freq="MS")  # the ends of the 12 monthly steps
DISCHARGE = {
    "a": 1.0 + 0.1 * np.arange(12),
    "b": 2.0 + 0.1 * np.arange(12),
    "c": 4.0 + 0.1 * np.arange(12),
}
"""m3/s at the catchment, one value per step, per run."""

DAYS = pd.date_range("2002-01-01", "2002-03-31", freq="D")
RECORD = np.where(DAYS.month == 1, 1.0, np.where(DAYS.month == 2, 3.0, 5.0))
RECORD[DAYS.get_loc(pd.Timestamp("2002-03-01"))] = 9.0  # the stamp of the March step reads 9


def make_runs(root: Path) -> Path:
    """Three sealed runs under `<root>/runs`, each with its own discharge series at the catchment
    and the same record."""
    for name, values in DISCHARGE.items():
        run = make_run(root, name)
        for table in ("timeseries", "records"):
            (run.path / "tables" / f"{table}.parquet").unlink()
        store = FolderStore(
            run.path, run.run_id, n_cells=N_CELLS, n_layers=N_LAYERS, precision="exact", n_time=12
        )
        store.write_table(
            "timeseries",
            pd.DataFrame(
                {
                    "station_id": "catchment",
                    "variable": "discharge",
                    "source": "model",
                    "component": "",
                    "timestep": np.arange(12),
                    "time": ENDS,
                    "value": values,
                    "unit": "m3 s-1",
                }
            ),
        )
        store.write_table(
            "records",
            pd.DataFrame(
                {
                    "variable": ["discharge"] * len(DAYS),
                    "station_id": ["NANCON"] * len(DAYS),
                    "time": DAYS,
                    "value": RECORD,
                    "unit": ["m3 s-1"] * len(DAYS),
                    "source": "observed",
                    "x": [5.0] * len(DAYS),
                    "y": [45.0] * len(DAYS),
                }
            ),
        )
    return root / "runs"


@pytest.fixture(scope="module")
def sites(tmp_path_factory) -> gpd.GeoDataFrame:
    root = tmp_path_factory.mktemp("campaign")
    runs = make_runs(root)
    frame = gpd.GeoDataFrame(
        {
            "site": ["a", "a", "b", "c", "d"],
            "case": ["low", "high", "low", "high", "high"],
            "run": ["a", "b", "c", "e", "a"],  # "e" has no run folder: left out of the band
            "status": ["completed"] * 5,
            "model.K": [1e-4, 2e-4, 5e-5, np.nan, 3e-4],
            "model.Sy": [0.05, 0.06, 0.05, 0.08, 0.09],
            "nse": [0.9, 0.8, 0.7, 0.65, np.nan],
            "catchment_area": [1e6, 2e6, 3e6, 4e6, 5e6],
        },
        geometry=[box(1000 * i, 0, 1000 * i + 500, 500) for i in range(5)],
        crs="EPSG:2154",
    )
    frame.attrs["runs"] = str(runs)
    return frame


# -- the tables --------------------------------------------------------------------------------


def test_sites_map_table_places_each_site_of_one_case(sites):
    table = figures.sites_map_table(sites, "nse", "high")
    assert list(table.columns) == ["site", "case", "x", "y", "value", "valued"]
    assert table["site"].tolist() == ["a", "c", "d"]
    np.testing.assert_allclose(table["x"], [1250.0, 3250.0, 4250.0])
    assert table["valued"].tolist() == [True, True, False]  # site d holds no score


def test_sites_map_refuses_several_cases_per_site_and_an_unknown_one(sites):
    with pytest.raises(DisplayError, match="several cases per site \\(low, high\\)"):
        figures.sites_map_table(sites, "nse")
    with pytest.raises(DisplayError, match="no case 'nope'.*low, high"):
        figures.sites_map_table(sites, "nse", "nope")


def test_sites_distribution_table_counts_the_share_at_or_above(sites):
    table = figures.sites_distribution_table(sites, "nse")
    rows = {(r.case, r.value): r.exceedance for r in table.itertuples()}
    assert rows == {
        ("low", 0.7): 100.0,
        ("low", 0.9): 50.0,
        ("high", 0.65): 100.0,
        ("high", 0.8): 50.0,
    }  # the NaN of site d is not a row
    assert table.attrs["missing"] == 1


def test_parameter_space_table_keeps_the_rows_with_both_and_counts_the_others(sites):
    table = figures.parameter_space_table(sites, "model.K", "model.Sy", "nse")
    assert list(table.columns) == ["site", "x", "y", "score"]
    assert table["site"].tolist() == ["a", "a", "b", "d"]  # site c holds no K: left out, counted
    assert table.attrs["missing"] == 1
    assert np.isnan(table["score"][3])  # the score of site d is kept as NaN, the row is not dropped


def test_ensemble_band_table_reads_the_band_and_the_measure_on_the_steps(sites):
    table = figures.ensemble_band_table(
        sites, "discharge", station="catchment", runs=sites.attrs["runs"]
    )
    assert list(table.columns) == ["time", "low", "median", "high", "observed"]
    assert len(table) == 12 and table.attrs["runs"] == 3  # the run "e" of site c is left out
    # per step the three runs give 1, 2, 4 (+ 0.1 t): the quantiles interpolate between them
    np.testing.assert_allclose(table["low"], 1.2 + 0.1 * np.arange(12))
    np.testing.assert_allclose(table["median"], 2.0 + 0.1 * np.arange(12))
    np.testing.assert_allclose(table["high"], 3.6 + 0.1 * np.arange(12))
    observed = table["observed"].to_numpy()
    # the mean of the record over each step, not the sample at the stamp of the step
    assert observed[0] == pytest.approx(1.0)  # January, stamped 2002-02-01
    assert observed[1] == pytest.approx(3.0)  # February, stamped 2002-03-01, not the 9 of that day
    assert observed[2] == pytest.approx((9.0 + 30 * 5.0) / 31)  # March
    assert np.isnan(observed[3])  # the record stops in March


def test_ensemble_band_refuses_an_unknown_station_and_names_the_ones_there(sites):
    with pytest.raises(DisplayError, match="has no discharge at 'NANCON', it has catchment"):
        figures.ensemble_band_table(sites, "discharge", station="NANCON", runs=sites.attrs["runs"])
    one = sites[sites["site"] == "b"]  # one row, one run
    with pytest.raises(DisplayError, match="a band needs 2"):
        figures.ensemble_band_table(one, "discharge", runs=sites.attrs["runs"])
    with pytest.raises(DisplayError, match="no variable 'nope'"):
        figures.ensemble_band_table(sites, "nope", runs=sites.attrs["runs"])
    no_run = sites.drop(columns="run")
    with pytest.raises(DisplayError, match="no 'run' column"):
        figures.ensemble_band_table(no_run, "discharge", runs=sites.attrs["runs"])


# -- the figures -------------------------------------------------------------------------------


def test_sites_map_colours_the_sites_of_one_case_and_draws_the_hollow_one(sites):
    fig = figures.sites_map(sites, "nse", case="high")
    assert len(fig.axes) == 2  # the map and its colour bar
    ax = fig.axes[0]
    assert ax.get_title(loc="left") == "nse of 3 sites"  # the title counts the sites of the case
    hollow = [c for c in ax.collections if c.get_label() == "no nse"]
    assert len(hollow) == 1 and len(hollow[0].get_offsets()) == 1  # site d, never dropped
    assert any(len(c.get_offsets()) == 2 for c in ax.collections)  # the two valued sites
    assert ax.get_aspect() == 1.0  # a map, with its scale bar
    assert fig.axes[1].get_ylabel() == "nse"


def test_sites_map_gives_the_unit_of_a_model_column(sites):
    fig = figures.sites_map(sites, "model.K", case="low")
    assert fig.axes[1].get_ylabel() == "model.K (m s$^{-1}$)"


def test_sites_map_of_one_site_gets_a_window_of_5_km(sites):
    fig = figures.sites_map(sites[sites["site"] == "b"], "nse")
    (x0, x1), _ = fig.axes[0].get_xlim(), fig.axes[0].get_ylim()
    assert x1 - x0 == pytest.approx(5000.0)


def test_sites_map_in_degrees_gets_no_scale_bar(sites):
    degrees = gpd.GeoDataFrame(
        {"site": ["a", "b"], "nse": [0.9, 0.8]},
        geometry=[box(5.0, 45.0, 5.01, 45.01), box(5.02, 45.0, 5.03, 45.01)],
        crs="EPSG:4326",
    )
    fig = figures.sites_map(degrees, "nse")
    assert not fig.axes[0].texts  # no scale bar: a bar in degrees reads no metre
    points = [c for c in fig.axes[0].collections if isinstance(c, PathCollection)]
    assert sum(len(c.get_offsets()) for c in points) == 2  # the two sites, coloured


def test_sites_map_refuses_a_missing_column_and_a_table_without_geometry(sites):
    with pytest.raises(DisplayError, match="no column 'nope'"):
        figures.sites_map(sites, "nope", case="low")
    plain = pd.DataFrame({"site": ["a"], "nse": [0.9]})
    with pytest.raises(DisplayError, match="no geometry"):
        figures.sites_map(plain, "nse")


def test_sites_distribution_draws_steps_with_a_marker(sites):
    fig = figures.sites_distribution(sites, "nse")
    ax = fig.axes[0]
    assert len(ax.lines) == 2
    assert all(line.get_drawstyle() == "steps-pre" for line in ax.lines)
    assert all(line.get_marker() == "o" for line in ax.lines)
    np.testing.assert_allclose(ax.lines[0].get_ydata(), [100.0, 50.0])  # case low, ascending values
    assert ax.get_ylabel() == "Sites at or above (%)"
    assert ax.get_xlabel() == "nse"
    assert "1 missing" in ax.texts[0].get_text()
    one = sites[sites["site"] == "b"]
    fig = figures.sites_distribution(one, "nse")
    line = fig.axes[0].lines[0]
    assert len(line.get_xdata()) == 1 and line.get_marker() == "o"  # one site: a point


def test_sites_distribution_gives_the_unit_of_a_model_column(sites):
    fig = figures.sites_distribution(sites, "model.K")
    assert fig.axes[0].get_xlabel() == "model.K (m s$^{-1}$)"


def test_parameter_space_colours_the_points_by_the_score(sites):
    fig = figures.parameter_space(sites, "model.K", "model.Sy", "nse")
    assert len(fig.axes) == 2  # the plane and its colour bar
    ax = fig.axes[0]
    assert fig.axes[1].get_ylabel() == "nse"
    assert ax.get_xlabel() == "model.K (m s$^{-1}$)" and ax.get_ylabel() == "model.Sy"
    assert ax.get_title(loc="right") == "4 points, 1 without both"  # the row without K is counted
    hollow = [c for c in ax.collections if c.get_label() == "no nse"]
    assert len(hollow) == 1 and len(hollow[0].get_offsets()) == 1  # site d, kept hollow


def test_parameter_space_refuses_a_missing_column(sites):
    with pytest.raises(DisplayError, match="no column 'nope'"):
        figures.parameter_space(sites, "model.K", "nope", "nse")


def test_ensemble_band_draws_the_band_the_median_and_the_measure(sites):
    fig = figures.ensemble_band(sites, "discharge", station="catchment", runs=sites.attrs["runs"])
    assert len(fig.axes) == 1
    ax = fig.axes[0]
    assert ax.get_ylabel() == "Stream discharge (m$^3$ s$^{-1}$)"
    band = next(c for c in ax.collections if c.get_label().startswith("10 to 90 %"))
    assert "3 runs" in band.get_label()
    median = next(line for line in ax.lines if line.get_label() == "median")
    np.testing.assert_allclose(median.get_ydata(), 2.0 + 0.1 * np.arange(12))
    measured = next(line for line in ax.lines if line.get_label() == "measured")
    assert measured.get_ydata()[1] == pytest.approx(3.0)  # the mean over the step, not the stamp


def test_the_gauge_of_one_site_is_not_drawn_over_a_band_of_sites(scratch):
    root = make_runs(scratch)
    names = sorted(one.name for one in root.iterdir() if (one / "tables").is_dir())
    table = pd.DataFrame({"run": names})
    run = open_run(root / names[1])
    records = run.table("records").drop(columns="run_id", errors="ignore")
    records["value"] *= 2.0
    (run.path / "tables" / "records.parquet").unlink()
    FolderStore(run.path, run.run_id, n_cells=20, n_layers=3, precision="exact").write_table(
        "records", records
    )
    band = figures.ensemble_band_table(table, "discharge", station="catchment", runs=root)
    assert "observed" not in band
