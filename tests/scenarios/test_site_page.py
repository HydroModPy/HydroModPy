"""The page of a run that solves nothing: site and data prepared, figures drawn, page written.

The project is the small synthetic one with file sources for the records, a geology map and
a stream network, played by an offline call: no solve, no network.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from matplotlib.figure import Figure

from hydromodpy.api import verbs
from hydromodpy.api.verbs import described
from hydromodpy.call import Bounds, Call
from hydromodpy.errors import ConfigError, DataError, UsageError
from hydromodpy.figures.report import report
from hydromodpy.figures.site import id_card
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


REPORT = ('run.mode="prepare"', "figures.report=true")
"""A run that solves nothing and writes the page of its site."""


def test_the_page_of_a_site_draws_what_the_data_allow(scratch):
    done = run(project_with_data(scratch, *REPORT), offline(scratch))
    folder = done.path / "figures"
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
    assert {p.stem for p in folder.glob("*.png")} == set(drawn)
    page = (folder / "report.html").read_text(encoding="utf-8")
    assert page.count("<img") == len(drawn)  # the page holds its figures
    # the groundwater level was not loaded: the page says which figure it lacks and why
    assert "records_groundwater_level" in page and "Figures not drawn" in page
    assert "no groundwater_level record is loaded" in page
    assert "Data not loaded" not in page
    with pytest.raises(UsageError, match="E001.*stopped after the step data"):
        report(done)  # it would replace the page with one that lacks every figure
    assert (folder / "report.html").read_text(encoding="utf-8") == page


def test_the_stations_of_a_site_are_a_table(scratch):
    done = run(project_with_data(scratch, *REPORT), offline(scratch))
    table = pd.read_csv(done.path / "figures" / "stations.csv")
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
    page = (done.path / "figures" / "report.html").read_text(encoding="utf-8")
    assert "<th>kind</th>" in page and "ONDE1" in page  # the inventory is on the page


@pytest.mark.parametrize("until", ["site", "data", "model"])
def test_a_project_without_data_still_has_its_page(scratch, until):
    done = run(small(scratch, *REPORT, f'run.until="{until}"'), offline(scratch))
    assert (done.path / "figures" / "map_relief.png").is_file()  # the DEM alone is enough
    page = (done.path / "figures" / "report.html").read_text(encoding="utf-8")
    assert "<img" in page and "records_discharge" in page and "climate" in page


def test_the_page_takes_the_figures_of_the_project(scratch):
    """A map of the ground of its cells, asked in [figures.draw], stands with the ones of the site."""
    asked = 'figures.draw.top={figure="map", variable="ground_altitude"}'
    done = run(small(scratch, *REPORT, 'run.until="model"', asked), offline(scratch))
    page = (done.path / "figures" / "report.html").read_text(encoding="utf-8")
    assert "variable = ground_altitude" in page


def test_a_run_without_a_report_writes_no_page(scratch):
    done = run(small(scratch, REPORT[0]), offline(scratch))
    assert not (done.path / "figures").exists()


LOST = 'data.geology.sources=[{source="file", path="nope.gpkg", code_column="zone"}]'


def test_a_refused_source_does_not_stop_the_others(scratch):
    project = project_with_data(scratch, *REPORT, LOST)
    with pytest.warns(UserWarning, match=r"\[data.geology\] is missing, the run goes on"):
        done = run(project, offline(scratch))
    assert done.status == "completed"
    assert set(done.table("records")["variable"]) >= {"discharge", "pet"}
    assert "E200" in described(done)["missing"]["geology"]
    assert not (done.path / "figures" / "map_geology.png").exists()
    page = (done.path / "figures" / "report.html").read_text(encoding="utf-8")
    assert "Data not loaded" in page and "geology path not found" in page and "map_geology" in page
    # the file is there now: the run is played again, the one that lacked it does not answer
    again = run(project_with_data(scratch, *REPORT), offline(scratch))
    assert again.path != done.path and "missing" not in described(again)


@pytest.mark.parametrize(
    "keys",
    [
        ('run.refused_data="raise"',),
        ('run.until="mesh"',),
        ('run.mode="simulation"',),
    ],
)
def test_a_run_that_needs_its_data_stops(scratch, keys):
    with pytest.raises(DataError, match="E200.*geology"):
        run(project_with_data(scratch, 'run.mode="prepare"', LOST, *keys), offline(scratch))


def test_a_wrong_key_stops_a_run_that_keeps_going(scratch):
    """The host is refused by the call, not by the server: nothing was asked."""
    web = 'data.temperature.sources=[{source="url", url="https://a.org/t.csv"}]'
    with pytest.raises(ConfigError, match="E107"):
        run(project_with_data(scratch, REPORT[0], web), offline(scratch))


def test_a_formula_misses_the_kind_it_reads(scratch):
    lost = 'data.temperature.sources=[{source="file", path="nope.csv"}]'
    keys = [REPORT[0], lost, "data.pet={formula='oudin'}"]
    with pytest.warns(UserWarning, match="pet"):
        done = run(small(scratch, *keys), offline(scratch))
    assert set(described(done)["missing"]) == {"temperature", "pet"}


BOX = """
[run]
mode = "prepare"
name = "box"

[site]
crs = "EPSG:2154"
bbox = [0.0, 0.0, 1000.0, 1000.0]

[data.hydrography]
sources = [{ source = "file", path = "streams.gpkg" }]

[data.geology]
sources = [{ source = "file", path = "geo.gpkg", code_column = "zone" }]

[[export]]
variable = ["catchment", "stream_network", "stream_network_observed"]
file = "box.gpkg"

[[export]]
variable = "inputs"

[figures]
report = true
"""
"""The data of a rectangle, without a DEM nor a model."""


def test_a_box_is_enough_to_load_data(scratch):
    project_with_data(scratch)  # for its files
    file = scratch / "box.toml"
    file.write_text(BOX)
    assert verbs.check(str(file))["valid"] is True
    said = verbs.run(str(file), call=offline(scratch))
    assert (said["status"], said["until"], said["area_km2"]) == ("completed", "data", 1.0)
    folder = Path(said["run"])
    assert (folder / "exports" / "inputs" / "streams.gpkg").is_file()
    drawn = {p.stem for p in (folder / "figures").glob("*.png")}
    assert drawn == {"map_streams", "map_geology"}
    page = (folder / "figures" / "report.html").read_text(encoding="utf-8")
    assert "the site has no DEM" in page


@pytest.mark.parametrize(
    ("keys", "says"),
    [
        (['run.until="site"'], "E102.*needs a DEM"),
        (['run.until="mesh"'], "E102.*needs a DEM"),
        (['run.mode="simulation"'], "E102.*needs a DEM"),
        (['site.crs="EPSG:4326"'], "E101.*in degrees"),
    ],
)
def test_the_check_and_the_run_refuse_a_missing_dem_alike(scratch, keys, says):
    project_with_data(scratch)
    file = scratch / "box.toml"
    file.write_text(BOX)
    for verb in (verbs.check, verbs.run):
        with pytest.raises(ConfigError, match=says):
            verb(str(file), set=keys, call=offline(scratch))


def test_a_box_without_a_dem_says_its_crs(scratch):
    file = scratch / "box.toml"
    file.write_text(BOX.replace('crs = "EPSG:2154"\n', ""))
    with pytest.raises(ConfigError, match="E102.*needs its crs"):
        verbs.check(str(file))


def test_the_old_mode_names_the_new_keys(scratch):
    with pytest.raises(ConfigError, match='write mode = "prepare", and report = true'):
        small(scratch, 'run.mode="overview"')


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
