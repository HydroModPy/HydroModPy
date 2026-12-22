"""The vertical sections: `section_table` and `stream_profile_table` numbers on a hand-made run,
then the figures that draw them, and the refusals.

The run is the 5 x 4 mesh of `run_folders.make_run` (cells of 10 m, 3 layers, 12 monthly periods of
2002): the ground is 60 m everywhere, the layers run from 60 m down to 30 m, `head` is
100 + 10 l + f and the water table 50 + t, and the cells 16 to 19 are inactive. A south-north
line at x = 5 crosses the cells 12, 8, 4 and 0 over the distances 10 to 50 m.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from hydromodpy.errors import DisplayError, NotFoundError
from hydromodpy.figures.sections import (
    FIGURES,
    section,
    section_table,
    stream_profile,
    stream_profile_table,
)
from hydromodpy.runs.zarr_store import FolderStore
from tests.unit.run_folders import make_run, time_of

LINE = [[5.0, 0.0], [5.0, 50.0]]
CELLS = [12, 8, 4, 0]
STARTS = [10.0, 20.0, 30.0, 40.0]
ENDS = [20.0, 30.0, 40.0, 50.0]


def test_figures_registered() -> None:
    assert set(FIGURES) == {"section", "stream_profile"}


def test_section_table_water_table(scratch) -> None:
    table = section_table(make_run(scratch), "water_table_altitude", line=LINE, time="last")
    assert table.columns.tolist() == [
        "start", "end", "cell", "layer", "top", "bottom", "base", "ground", "bed", "water_table", "value",
    ]  # fmt: skip
    assert table["cell"].tolist() == CELLS
    assert table["start"].tolist() == STARTS
    assert table["end"].tolist() == ENDS
    assert (table["layer"] == -1).all()
    np.testing.assert_allclose(table["ground"], 60.0)
    np.testing.assert_allclose(table["top"], 60.0)
    np.testing.assert_allclose(table["bottom"], 30.0)
    np.testing.assert_allclose(table["water_table"], 61.0)  # 50 + 11, the last period
    np.testing.assert_allclose(table["value"], 61.0)


def test_section_table_layered_head(scratch) -> None:
    table = section_table(make_run(scratch), "head", line=LINE, time="2002-06-30")
    assert len(table) == 4 * 3  # one row per piece of cell and per layer
    one = table[table["cell"] == 0].set_index("layer")
    np.testing.assert_allclose(one["value"], [100.0, 110.0, 120.0])
    np.testing.assert_allclose(one["top"], [60.0, 50.0, 40.0])
    np.testing.assert_allclose(one["bottom"], [50.0, 40.0, 30.0])
    np.testing.assert_allclose(one["water_table"], 55.0)  # 50 + 5, June 2002
    assert table["start"].tolist() == sorted(table["start"])


def test_section_table_solute(scratch) -> None:
    run = make_run(scratch, solutes=("nitrate", "chloride"))
    nitrate = section_table(run, "concentration", line=LINE, solute="nitrate")
    chloride = section_table(run, "concentration", line=LINE, solute="chloride")
    np.testing.assert_allclose(nitrate["value"], 1.0)
    np.testing.assert_allclose(chloride["value"], 2.0)
    with pytest.raises(NotFoundError):
        section_table(run, "concentration", line=LINE)  # two solutes, none picked


def test_section_default_line_through_the_catchment(scratch) -> None:
    """No outlet in this run, so the default line is west-east through the middle of the catchment."""
    table = section_table(make_run(scratch))
    assert table["cell"].tolist() == [4, 5, 6, 7]  # the row at y = 30 to 40 m, all active
    assert table["start"].tolist() == [0.0, 10.0, 20.0, 30.0]
    assert table["end"].tolist() == [10.0, 20.0, 30.0, 40.0]


@pytest.mark.parametrize(
    "line",
    [[[5.0, 5.0]], [[100.0, 100.0], [200.0, 200.0]], [[5.0, 0.0], [5.0, 10.0]]],
)
def test_section_line_refused(scratch, line) -> None:
    with pytest.raises(DisplayError, match="E700"):
        section_table(make_run(scratch), line=line)


@pytest.mark.parametrize("variable", ["catchment_fraction", "connection_flow", "no_such_field"])
def test_section_variable_refused(scratch, variable) -> None:
    with pytest.raises(DisplayError):
        section_table(make_run(scratch), variable, line=LINE)


def test_section_figure_water_table(scratch) -> None:
    fig = section(make_run(scratch), line=LINE, time="last")
    ax = fig.axes[0]
    assert len(fig.axes) == 1
    assert ax.get_xlabel() == "Distance along the section (m)"
    assert ax.get_ylabel() == "Elevation (m)"
    right = ax.get_title(loc="right")
    assert "south to north" in right and "50 m" in right and "vertical exaggeration" in right
    lines = {line.get_label(): line for line in ax.get_lines()}
    np.testing.assert_allclose(lines["Water table"].get_ydata(), np.repeat(61.0, 2 * len(CELLS)))
    np.testing.assert_allclose(lines["Ground"].get_ydata(), np.repeat(60.0, 2 * len(CELLS)))
    np.testing.assert_allclose(lines["Model base"].get_ydata(), 30.0)
    np.testing.assert_allclose(lines["Layer interface"].get_ydata(), 50.0)
    assert "Seepage" in {c.get_label() for c in ax.collections}  # 61 m outcrops at 60 m


def test_section_figure_no_seepage_when_the_table_is_deep(scratch) -> None:
    fig = section(make_run(scratch), line=LINE, time="first")  # water table at 50 m under 60 m
    labels = {c.get_label() for c in fig.axes[0].collections}
    assert "Seepage" not in labels


def test_section_figure_layered(scratch) -> None:
    fig = section(make_run(scratch), "head", line=LINE, time="last")
    assert len(fig.axes) == 2  # the section and its colour bar
    ax, bar = fig.axes
    assert ax.get_title(loc="left") == "Hydraulic head (m)"
    assert bar.get_ylabel() == "Hydraulic head (m)"
    drawn = next(c for c in ax.collections if c.get_array() is not None)
    np.testing.assert_allclose(
        np.asarray(drawn.get_array()),
        100.0 + 10.0 * np.tile([0, 1, 2], 4) + np.repeat(CELLS, 3),
        rtol=1e-6,
    )
    lines = {line.get_label(): line for line in ax.get_lines()}
    assert set(lines) >= {"Ground", "Model base", "Layer interface", "Water table"}
    np.testing.assert_allclose(lines["Model base"].get_ydata(), 30.0)  # the base of the last layer


def test_section_out_and_back(scratch) -> None:
    """A line that comes back crosses the same cells again, further along the line."""
    table = section_table(make_run(scratch), line=[*LINE, LINE[0]])
    assert table["cell"].tolist() == CELLS + CELLS[::-1]
    assert table["start"].tolist() == [10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0]


def test_section_along_the_edge_of_an_inactive_cell(scratch) -> None:
    """The line y = 10 is the edge between the row 12 to 15 and the inactive row 16 to 19."""
    table = section_table(make_run(scratch), line=[[0.0, 10.0], [40.0, 10.0]])
    assert table["cell"].tolist() == [12, 13, 14, 15]


def test_section_breaks_where_the_line_leaves_the_mesh(scratch) -> None:
    line = [[5.0, 45.0], [-20.0, 45.0], [-20.0, 35.0], [5.0, 35.0]]
    fig = section(make_run(scratch), line=line)
    ground = {one.get_label(): one for one in fig.axes[0].get_lines()}["Ground"]
    x = ground.get_xdata()
    assert np.isnan(ground.get_ydata()).sum() == 1
    assert x[np.flatnonzero(np.isnan(x))[0] + 1] == 55.0  # 25 m out, 10 m south, 20 m back


def test_section_of_a_lake_in_the_first_layer(scratch) -> None:
    """A lake that took the place of the layer 0 of the cells 8 and 4 lies at 50 m, its stage at 57 m."""
    run = make_run(scratch)
    add_lake(run, [8, 4], stage=57.0)
    table = section_table(run, line=LINE)
    np.testing.assert_allclose(table["bed"], [np.nan, 50.0, 50.0, np.nan])
    ax = section(run, line=LINE).axes[0]
    water = next(c for c in ax.collections if c.get_label() == "Lake")
    box = water.get_datalim(ax.transData)
    assert (box.x0, box.x1, box.y0, box.y1) == (20.0, 40.0, 50.0, 57.0)
    ground = next(line for line in ax.get_lines() if line.get_label() == "Ground")
    x, y = ground.get_data()
    assert not np.isfinite(y[(x > 20.0) & (x < 40.0)]).any()  # no ground line in the water
    dots = next(c for c in ax.collections if c.get_label() == "Seepage")
    assert dots.get_offsets()[:, 0].tolist() == [15.0, 45.0]


def test_a_section_reads_the_stage_of_its_own_period(scratch) -> None:
    run = make_run(scratch)
    add_lake(run, [8, 4], stage=np.linspace(52.0, 57.5, 12))
    for time, stage in (("first", 52.0), ("last", 57.5)):
        ax = section(run, line=LINE, time=time).axes[0]
        water = next(c for c in ax.collections if c.get_label() == "Lake")
        assert water.get_datalim(ax.transData).y1 == stage


def test_a_section_of_a_flow_is_over_the_area_of_each_cell(scratch) -> None:
    ax = section(make_run(scratch), "budget_recharge", line=LINE).axes[0]
    drawn = np.asarray(ax.collections[0].get_array(), dtype=float)
    # (cell + 1) * 2**-20 m3/s over 100 m2
    expected = (np.array(CELLS) + 1.0) * 2.0**-20 * 86_400_000.0 / 100.0
    np.testing.assert_allclose(np.unique(drawn), np.unique(expected))


def test_the_exaggeration_is_the_one_of_the_finished_figure(scratch) -> None:
    fig = section(make_run(scratch), line=LINE)
    fig.draw_without_rendering()
    ax = fig.axes[0]
    box, (width, height) = ax.get_position(), fig.get_size_inches()
    (west, east), (low, high) = ax.get_xlim(), ax.get_ylim()
    drawn = (box.height * height / (high - low)) / (box.width * width / (east - west))
    said = float(ax.get_title(loc="right").rsplit(" x", 1)[1])
    assert said == pytest.approx(drawn, rel=0.02)


def add_lake(run, cells, stage) -> None:
    """Open water on some cells, their first layer inactive, and the stage of the lake."""
    from tests.unit.run_folders import N_CELLS, N_LAYERS

    store = FolderStore(
        run.path, run.run_id, n_cells=N_CELLS, n_layers=N_LAYERS, precision="exact", n_time=12
    )
    water = np.isin(np.arange(N_CELLS), cells)
    store.write_array("open_water", water, ("face",), {"long_name": "open water", "units": "1"})
    activity = run.field("cell_activity").values.copy()
    activity[0, water] = 0
    store.root()["cell_activity"][:] = activity
    frame = run.table("timeseries")
    rows = frame[frame["station_id"] == frame["station_id"].iloc[0]].drop_duplicates("timestep")
    lake = rows.assign(station_id="lake:res0", variable="stage", value=stage, unit="m")
    reach = lake.assign(station_id="net0:1", value=1.0)  # a reach has a stage too
    (run.path / "tables" / "timeseries.parquet").unlink()
    store.write_table("timeseries", pd.concat([frame, lake, reach]).drop(columns="run_id"))


def add_streams(run) -> None:
    """A `stream_reaches` table and the stage, depth and exchange series of its reaches.

    The main branch runs over the cells 12, 8, 4, 0 (reaches 0 to 3, 10 m each); a tributary
    (reach 4, 5 m) joins reach 1, so the longest head-to-outlet path is the main branch.
    """
    from hydromodpy.io import write_parquet
    from hydromodpy.store import FORMAT, arrow_schema, conform

    cells = [12, 8, 4, 0, 13]
    reaches = pd.DataFrame(
        {
            "network_id": ["net0"] * 5,
            "reach": [0, 1, 2, 3, 4],
            "reach_id": [f"net0:{r}" for r in range(5)],
            "face": cells,
            "layer": [0] * 5,
            "bed_top": [40.0, 38.0, 36.0, 34.0, 37.0],
            "bed_thickness": [1.0] * 5,
            "length": [10.0, 10.0, 10.0, 10.0, 5.0],
            "width": [2.0] * 5,
            "slope": [0.01] * 5,
            "bed_conductivity": [1e-5] * 5,
            "manning": [0.035] * 5,
            "upstream_fraction": [1.0, 1.0, 1.0, 1.0, 0.3],
            "strahler": [1] * 5,
            "downstream": [[1], [2], [3], [], [1]],
        }
    )
    path = run.path / "tables" / "stream_reaches.parquet"
    write_parquet(
        path,
        conform("stream_reaches", reaches, run.run_id),
        {"hmp.schema": "stream_reaches", "hmp.format": str(FORMAT)},
        schema=arrow_schema("stream_reaches"),
    )
    ends, _, _ = time_of()
    times = pd.to_datetime(ends.astype("datetime64[s]").astype("int64"), unit="s", utc=True)
    rows = []
    for step, time in enumerate(times):
        for reach, bed in zip(range(5), [40.0, 38.0, 36.0, 34.0, 37.0], strict=True):
            for variable, value, unit in (
                ("stage", bed + 0.5, "m"),
                ("reach_depth", 0.5, "m"),
                ("aquifer_to_stream", 1e-6 if reach < 3 else -1e-6, "m3 s-1"),
            ):
                rows.append(
                    {
                        "station_id": f"net0:{reach}",
                        "variable": variable,
                        "source": "model",
                        "component": "",
                        "timestep": step,
                        "time": time,
                        "value": value,
                        "unit": unit,
                    }
                )
    frame = pd.concat(
        [pd.read_parquet(run.path / "tables" / "timeseries.parquet"), pd.DataFrame(rows)]
    )
    write_parquet(
        run.path / "tables" / "timeseries.parquet",
        conform("timeseries", frame, run.run_id),
        {"hmp.schema": "timeseries", "hmp.format": str(FORMAT)},
        schema=arrow_schema("timeseries"),
    )


def test_stream_profile_table(scratch) -> None:
    run = make_run(scratch)
    add_streams(run)
    table = stream_profile_table(run)
    assert table["reach_id"].tolist() == ["net0:0", "net0:1", "net0:2", "net0:3"]
    np.testing.assert_allclose(table["distance"], [5.0, 15.0, 25.0, 35.0])
    np.testing.assert_allclose(table["length"], 10.0)
    np.testing.assert_allclose(table["bed"], [40.0, 38.0, 36.0, 34.0])
    np.testing.assert_allclose(table["stage"], [40.5, 38.5, 36.5, 34.5])
    np.testing.assert_allclose(table["depth"], 0.5)
    np.testing.assert_allclose(
        table["aquifer_head"], [112.0, 108.0, 104.0, 100.0]
    )  # head = 100 + face
    np.testing.assert_allclose(table["aquifer_to_stream"][:3], 1e-6)
    assert table["aquifer_to_stream"].iloc[3] == -1e-6


def test_stream_profile_figure(scratch) -> None:
    run = make_run(scratch)
    add_streams(run)
    fig = stream_profile(run)
    ax = fig.axes[0]
    assert len(fig.axes) == 1
    assert ax.get_xlabel() == "Distance from the head along the main branch (km)"
    assert ax.get_ylabel() == "Elevation (m)"
    labels = {line.get_label(): line for line in ax.get_lines()}
    np.testing.assert_allclose(labels["Streambed"].get_xdata(), [0.005, 0.015, 0.025, 0.035])
    np.testing.assert_allclose(labels["Stage"].get_ydata(), [40.5, 38.5, 36.5, 34.5])
    fills = {c.get_label() for c in ax.collections}
    assert {"Gaining", "Losing"} <= fills
    assert "4 reaches" in ax.get_title(loc="right")


def test_stream_profile_refused_without_streams(scratch) -> None:
    with pytest.raises(DisplayError, match="E700"):
        stream_profile_table(make_run(scratch))
