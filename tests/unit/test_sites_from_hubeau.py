"""The table of sites that Hub'Eau makes: which gauges are kept, why the others are not, the file.

No request leaves: the service is the fake one of `test_stations.py`.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest
from pydantic import ValidationError

from hydromodpy.api import verbs
from hydromodpy.call import Call, OutOfBounds
from hydromodpy.campaign.run import chosen_sites
from hydromodpy.campaign.sites import from_hubeau, make_table, values_of
from hydromodpy.config.sites import HubeauOptions, SitesOptions
from hydromodpy.errors import ConfigError, DataError
from tests.small_project import TEXT, small_file
from tests.unit.test_stations import online, wire  # noqa: F401  (fixtures)

BOX = [380_000.0, 6_810_000.0, 400_000.0, 6_830_000.0]


def station(gauge, opened="1970-01-01T00:00:00Z", closed=None, place=(-1.2, 48.4)) -> dict:
    lon, lat = place
    return {
        "code_station": gauge,
        "code_site": gauge[:8],
        "libelle_station": f"The river  at {gauge}",
        "longitude_station": lon,
        "latitude_station": lat,
        "date_ouverture_station": opened,
        "date_fermeture_station": closed,
    }


STATIONS = [
    station("J001401001"),
    station("J001401002", "2010-01-01T00:00:00Z"),  # a second station of the same place
    station("J111111101", "1990-01-01T00:00:00Z", "1999-12-31T00:00:00Z"),  # ten years, long ago
    station("J222222201", None),
    station("J333333301", place=(None, None)),
    station("J444444401", place=(-1.3, 48.41)),
]
AREAS = {"J0014010": 64.45, "J1111111": 20.0, "J2222222": 30.0, "J4444444": 900.0}


@pytest.fixture
def service(wire, online):  # noqa: F811
    wire.route("/referentiel/stations", {"data": STATIONS})
    sites = [{"code_site": k, "surface_bv": v} for k, v in AREAS.items()]
    wire.route("/referentiel/sites", {"data": sites})
    return wire, online[1]


def test_a_table_has_one_site_per_gauged_place(service):
    net, call = service
    found = from_hubeau({"bbox": BOX}, crs="EPSG:2154", call=call)
    assert found["site"].tolist() == ["J0014010", "J1111111", "J2222222", "J4444444"]
    first = found.iloc[0]
    assert (first["gauge"], first["gauge_area_km2"]) == ("J001401001", 64.45)
    assert first["name"] == "The river at J001401001"
    assert found.crs == "EPSG:2154" and 380_000 < first.geometry.x < 400_000
    assert values_of(first)["site.gauge"] == "J001401001"
    assert values_of(first)["site.outlet"] == [first.geometry.x, first.geometry.y]
    assert found.attrs["left_out"] == {
        "J333333301": "it has no coordinates",
        "J001401002": "another station of its site was open longer",
    }
    # the service is asked in degrees, on a box that holds the four corners
    west, south, east, north = map(float, net.params("/stations")[0]["bbox"].split(","))
    assert west < -1.25 < east and south < 48.4 < north


@pytest.mark.parametrize(
    ("asked", "kept", "why"),
    [
        ({"min_years": 9}, ["J0014010", "J1111111", "J4444444"], "opening day is not published"),
        ({"min_years": 15}, ["J0014010", "J4444444"], "it was open 10 years"),
        # ten years of record, none of them in the period that is asked
        (
            {"min_years": 5, "start": date(2000, 1, 1), "end": date(2020, 12, 31)},
            ["J0014010", "J4444444"],
            "it was open 0 years",
        ),
        ({"largest_area": "500 km2"}, ["J0014010", "J1111111", "J2222222"], "it drains 900 km2"),
        ({"smallest_area": "50 km2"}, ["J0014010", "J4444444"], "it drains 20 km2"),
    ],
)
def test_a_gauge_is_left_out_for_a_reason(service, asked, kept, why):
    found = from_hubeau({"bbox": BOX} | asked, crs="EPSG:2154", call=service[1])
    assert found["site"].tolist() == kept
    assert why in "; ".join(found.attrs["left_out"].values())


def project_of(scratch, table="gauges.csv", **asked):
    options = SitesOptions(table=table, hubeau=HubeauOptions(bbox=BOX, **asked))
    return SimpleNamespace(root=scratch, sites=options, site=SimpleNamespace(crs="EPSG:2154"))


@pytest.mark.parametrize("name", ["gauges.csv", "gauges.gpkg", "gauges.parquet"])
def test_the_file_is_written_once_then_it_is_the_truth(service, scratch, name):
    net, call = service
    project = project_of(scratch, name, min_years=15)
    made = chosen_sites(project, call)
    assert made["site"].tolist() == ["J0014010", "J4444444"]
    direct = from_hubeau(project.sites.hubeau, crs="EPSG:2154", call=call)
    # a file moves no outlet by more than a centimetre, whatever its format
    assert made.geometry.distance(direct.geometry).max() < 0.01
    asked = len(net.sent)
    chosen_sites(project, call)
    assert len(net.sent) == asked


def test_a_table_you_edited_is_kept(service, scratch):
    net, call = service
    project = project_of(scratch)
    make_table(project, call)
    path = scratch / "gauges.csv"
    path.write_text(path.read_text().replace("J0014010,", "nancon,", 1))
    assert "nancon" in chosen_sites(project, call)["site"].tolist()
    assert pd.read_csv(path)["opened"].iloc[0] == "1970-01-01"


def test_what_makes_no_table_is_refused(service, scratch):
    _, call = service
    with pytest.raises(DataError, match="E207.*no gauge.*it was open"):
        from_hubeau({"bbox": BOX, "min_years": 500}, crs="EPSG:2154", call=call)
    with pytest.raises(ConfigError, match="E102.*needs a crs"):
        from_hubeau({"bbox": BOX}, call=call)
    with pytest.raises(ValidationError, match="xmin < xmax"):
        HubeauOptions(bbox=[1.0, 0.0, 0.0, 1.0])
    with pytest.raises(ConfigError, match="writes a .csv"):
        make_table(project_of(scratch, "gauges.geojson"), call)
    with pytest.raises(OutOfBounds, match="allowed roots"):
        make_table(project_of(scratch, "/nowhere/gauges.csv"), call)
    offline = Call.bounded(scratch)
    with pytest.raises(ConfigError, match="E107.*--allow-host hubeau"):
        make_table(project_of(scratch), offline)
    assert not (scratch / "gauges.csv").exists()


def test_a_check_asks_nothing_to_the_service(service, scratch):
    net, _ = service
    file = small_file(
        scratch, TEXT + f'\n[sites]\ntable = "gauges.csv"\n[sites.hubeau]\nbbox = {BOX}\n'
    )
    said = verbs.check(str(file))
    assert said["valid"] and "asks Hub'Eau" in said["cases"]
    assert net.sent == [] and not (scratch / "gauges.csv").exists()
