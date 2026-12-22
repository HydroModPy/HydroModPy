"""The overview of a project end to end: site and data prepared, figures drawn, page written.

The project is the small synthetic one with file sources for the records, a geology map and
a stream network, played by an offline call: no solve, no run folder, no network.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from matplotlib.figure import Figure

from hydromodpy.call import Bounds, Call
from hydromodpy.figures.site import id_card
from hydromodpy.pipeline.overview import overview
from hydromodpy.pipeline.run import run
from tests.small_project import small, write_record

DAYS = pd.date_range("2001-01-01", "2001-12-31", freq="D")


def project_with_data(root: Path, *extra: str):
    """The small project with chronicles, a geology map and a stream network in its [data]."""
    import geopandas as gpd
    from shapely.geometry import LineString, box

    series = pd.Series(0.01 + 0.001 * np.arange(DAYS.size), index=DAYS)
    states = pd.Series([1, 2, 3, 4, 5] * 73, index=DAYS[:365])
    sets = [
        'site.name = "demo"',
        write_record(root, "discharge", "m3/s", {"A": (500.0, 500.0, series)}),
        write_record(root, "flow_state", "code", {"ONDE1": (500.0, 600.0, states)}),
        write_record(root, "water_quality", "mg/L", {"WQ1": (700.0, 700.0, series * 100)}),
        write_record(
            root, "precipitation", "mm/day", {"RAIN": (500.0, 900.0, pd.Series(2.0, index=DAYS))}
        ),
        write_record(root, "pet", "mm/day", {"PET": (500.0, 900.0, pd.Series(1.0, index=DAYS))}),
        'data.geology.sources=[{source="file", path="geo.gpkg", code_column="zone"}]',
        'data.hydrography.sources=[{source="file", path="streams.gpkg"}]',
        *extra,
    ]
    gpd.GeoDataFrame(
        {"zone": ["1", "2"]},
        geometry=[box(0, 0, 600, 1000), box(600, 0, 1000, 1000)],
        crs="EPSG:2154",
    ).to_file(root / "geo.gpkg", driver="GPKG")
    gpd.GeoDataFrame(
        geometry=[LineString([(100, 100), (500, 500), (900, 900)])], crs="EPSG:2154"
    ).to_file(root / "streams.gpkg", driver="GPKG")
    return small(root, *sets)


def offline(root: Path) -> Call:
    """A call that allows no host, so nothing is fetched."""
    return dataclasses.replace(Call.local(root), bounds=Bounds(hosts=frozenset()))


def test_the_overview_draws_what_the_data_allow(scratch):
    project = project_with_data(scratch)
    folder = overview(project, offline(scratch))
    assert folder == scratch / "overview" / "demo"
    drawn = [
        "map_relief",
        "map_geology",
        "map_streams",
        "site_card",
        "climate",
        "records_discharge",
        "records_flow_state",
        "records_water_quality",
    ]
    for name in drawn:
        assert (folder / f"{name}.png").is_file(), name
    assert (folder / "stations.csv").is_file() and (folder / "index.html").is_file()
    page = (folder / "index.html").read_text(encoding="utf-8")
    assert page.count("<img") == len(drawn)  # the page holds its figures
    # the groundwater level was not loaded: the page says which figure it lacks and why
    assert "records_groundwater_level" in page and "Not drawn" in page
    assert "no groundwater_level record is loaded" in page
    assert not (scratch / "runs").exists()  # no solve, no run folder


def test_the_station_inventory_of_the_overview(scratch):
    project = project_with_data(scratch)
    folder = overview(project, offline(scratch))
    table = pd.read_csv(folder / "stations.csv")
    assert set(table["kind"]) == {
        "discharge",
        "flow_state",
        "water_quality",
        "precipitation",
        "pet",
    }
    gauge = table[(table["kind"] == "discharge")].iloc[0]
    assert gauge["id"] == "A" and gauge["first"] == "2001-01-01" and gauge["last"] == "2001-12-31"
    assert gauge["values"] == 365 and gauge["missing"] == 0.0
    assert gauge["source"] == "file"
    page = (folder / "index.html").read_text(encoding="utf-8")
    assert "<th>kind</th>" in page and "ONDE1" in page  # the inventory is on the page


def test_a_project_without_data_still_gives_its_overview(scratch):
    project = small(scratch, 'site.name = "bare"')
    folder = overview(project, offline(scratch))
    assert folder == scratch / "overview" / "bare"
    assert (folder / "map_relief.png").is_file()  # the DEM alone is enough for the relief map
    assert (folder / "stations.csv").is_file()
    page = (folder / "index.html").read_text(encoding="utf-8")
    assert "<img" in page and "records_discharge" in page and "climate" in page


def test_the_overview_folder_can_be_given(scratch):
    project = project_with_data(scratch)
    folder = overview(project, offline(scratch), folder=scratch / "elsewhere")
    assert folder == scratch / "elsewhere" and (folder / "index.html").is_file()


def test_a_refused_source_does_not_stop_the_overview(scratch):
    project = project_with_data(
        scratch, 'data.geology.sources=[{source="file", path="nope.gpkg", code_column="zone"}]'
    )
    folder = overview(project, offline(scratch))
    assert (folder / "map_relief.png").is_file()  # the site alone is enough
    assert (folder / "records_discharge.png").is_file()  # the records loaded on their own
    assert (folder / "stations.csv").is_file() and (folder / "index.html").is_file()
    assert not (folder / "map_geology.png").exists()  # the refused geology is not drawn
    page = (folder / "index.html").read_text(encoding="utf-8")
    assert "Not drawn" in page
    assert "geology path not found" in page and "E200" in page  # the refusal, on one line
    assert "map_geology" in page  # and the figure that lacked it
    assert "\n" not in page.split("geology path not found")[1].split("</td>")[0]  # one line


def test_every_option_of_the_overview_carries_a_sentence():
    import inspect
    from typing import Annotated, get_args, get_origin

    for name, param in inspect.signature(overview, eval_str=True).parameters.items():
        if param.annotation is inspect.Parameter.empty or name == "project":
            continue
        assert get_origin(param.annotation) is Annotated, name
        assert isinstance(get_args(param.annotation)[1], str) and get_args(param.annotation)[1]


def test_the_id_card_of_a_run(scratch):
    done = run(small(scratch, 'run.name = "card"'))
    fig = id_card(done)
    assert isinstance(fig, Figure)
    texts = [t.get_text() for ax in fig.axes for t in ax.texts]
    assert "Solver" in texts and "modflow6" in texts
    assert "Cells" in texts and str(done.grid().n_cells) in texts and "Steps" in texts
    assert "K" in texts and "0.0001 m s-1" in texts  # the K of [model] of the small project
    balance = done.table("mass_balance")
    expected = f"{balance.loc[balance['quantity'] == 'water', 'percent_error'].abs().max():.2g} %"
    assert expected in texts  # the largest closure error of the water
    assert "no record" in texts  # the small project loads no discharge
    assert not (scratch / "overview").exists()  # the run does not draw an overview
