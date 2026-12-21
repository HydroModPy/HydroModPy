"""Station series: Hub'Eau chronicles replayed from the cache, Hub'Eau over a fake wire, files.

Values of the replay and of the files are the ones the v2 returns on the same folders (computed
once with the v2 Python). Nothing opens the network: a Call with no host replays the cache, and
the fresh requests go through a fake `requests.Session.request`.
"""

from __future__ import annotations

import shutil
import warnings
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest
from shapely.geometry import box

from hydromodpy.call import Call
from hydromodpy.data import chronicles, stations
from hydromodpy.data.source import Request
from hydromodpy.errors import DataError

EXAMPLES = Path("/home/bb/.cache/hmp-frozen/74654eb1d/examples/data")
ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases/"
    "projects/example_04/nancon_intermittence_mf6/tables/timeseries.parquet"
)
BOX = (385087.5, 6814387.5, 396862.5, 6827287.5)  # the Nancon, EPSG:2154
START, END = datetime(2015, 1, 1), datetime(2020, 12, 31)
HUBEAU = ("hubeau.eaufrance.fr",)

needs_examples = pytest.mark.skipif(
    not (EXAMPLES / "hydrometry").is_dir(), reason="the v2 examples are not on this machine"
)


def request_of(
    root: Path, variable: str, *, start=START, end=END, bbox=None, mask=None, crs="EPSG:2154"
) -> Request:
    return Request(variable, root / variable, bbox=bbox, crs=crs, mask=mask, start=start, end=end)


# -- Hub'Eau chronicles replayed from the cache ----------------------------------------------------

# station: (count, sum, first three, last, (lon, lat)), from the v2 loader on the same folder
REPLAY = {
    "J001401001": (2192, 1453.987, [0.583, 0.604, 0.658], 1.892, (-1.196450736, 48.375583015)),
    "J062661001": (2192, 874.873, [0.47, 0.466, 0.465], 2.817, (-2.042997801, 48.272685076)),
    "J301433001": (
        2192,
        1437.1049999999998,
        [0.586, 0.627, 0.672],
        2.067,
        (-4.014156013, 48.604890769),
    ),
    "J721401001": (2192, 1235.901, [0.839, 0.811, 0.835], 2.788, (-1.779692486, 48.180859874)),
    "J751301001": (
        2192,
        435.62300000000005,
        [0.211, 0.182, 0.191],
        0.64,
        (-1.993295072, 47.995407599),
    ),
}


@pytest.fixture
def cached(scratch: Path) -> Path:
    """A data root that holds the cached Hub'Eau chronicles of the v2 examples."""
    folder = scratch / "data" / "hydrometry"
    folder.mkdir(parents=True)
    for path in (EXAMPLES / "hydrometry").glob("hydrometry_hubeau_*"):
        shutil.copy(path, folder / path.name)
    return scratch / "data"


@needs_examples
def test_the_cached_chronicles_replay_to_the_v2_values_with_no_host(cached: Path):
    before = sorted(p.name for p in (cached / "hydrometry").iterdir())
    spec = stations.HydrometryHubeau(source="hubeau", station_ids=list(REPLAY), product="QmnJ")
    call = Call.bounded(cached.parent, hosts=(), data_root=cached)
    loaded = stations.SOURCES["hydrometry_hubeau"](spec, request_of(cached, "hydrometry"), call)
    assert [r.station_id for r in loaded.records] == list(REPLAY)
    for rec in loaded.records:
        count, total, first, last, place = REPLAY[rec.station_id]
        assert (rec.variable, rec.unit, rec.source) == ("discharge", "m3/s", "hubeau")
        assert rec.values.size == rec.stamps.size == count
        assert rec.values.sum() == total
        assert list(rec.values[:3]) == first
        assert rec.values[-1] == last
        assert (rec.x, rec.y, rec.crs) == (*place, "EPSG:4326")
        assert str(rec.stamps[0]) == "2015-01-01T00:00:00"
        assert str(rec.stamps[-1]) == "2020-12-31T00:00:00"
        assert rec.stamps.dtype == np.dtype("datetime64[s]")
    assert sorted(p.name for p in (cached / "hydrometry").iterdir()) == before


@needs_examples
def test_a_longer_window_than_the_cache_reaches_for_the_host_and_is_refused(cached: Path):
    spec = stations.HydrometryHubeau(source="hubeau", station_ids=["J001401001"], product="QmnJ")
    call = Call.bounded(cached.parent, hosts=(), data_root=cached)
    with pytest.raises(Exception, match="hubeau.eaufrance.fr") as raised:
        stations.SOURCES["hydrometry_hubeau"](
            spec, request_of(cached, "hydrometry", end=datetime(2021, 12, 31)), call
        )
    assert raised.value.code == "E107"


# -- Hub'Eau over a fake wire ----------------------------------------------------------------------


class Reply:
    def __init__(self, status=200, payload=None):
        self.status_code, self.payload, self.headers = status, payload, {}

    def json(self):
        return self.payload

    def close(self):
        pass


class Wire:
    """The requests a source sent, and the payload each url suffix answers."""

    def __init__(self):
        self.sent: list[tuple[str, dict]] = []
        self.routes: list[tuple[str, object]] = []

    def route(self, suffix: str, answer) -> None:
        self.routes.append((suffix, answer))

    def count(self, suffix: str) -> int:
        return sum(1 for url, _ in self.sent if url.endswith(suffix))

    def params(self, suffix: str) -> list[dict]:
        return [p for url, p in self.sent if url.endswith(suffix)]


@pytest.fixture
def wire(monkeypatch) -> Wire:
    import requests

    from hydromodpy.data import http

    net = Wire()

    def request(self, method, url, **kw):
        params = dict(kw.get("params") or {})
        net.sent.append((url, params))
        for suffix, answer in net.routes:
            if url.endswith(suffix):
                payload = answer(params) if callable(answer) else answer
                return Reply(404) if payload is None else Reply(200, payload)
        raise AssertionError(f"no route for {url}")

    monkeypatch.setattr(requests.Session, "request", request)
    monkeypatch.setattr(
        http.socket, "getaddrinfo", lambda h, p: [(2, 1, 6, "", ("93.184.216.34", 0))]
    )
    monkeypatch.setattr(stations.time, "sleep", lambda s: None)
    return net


@pytest.fixture
def online(scratch: Path):
    root = scratch / "data"
    return root, Call.bounded(scratch, hosts=HUBEAU, data_root=root)


def hydro_net(
    net: Wire, series: dict[str, list[tuple[str, float]]], rows: dict[str, dict] | None = None
):
    """Stations of the referential (with dates and a place) and their daily observations."""
    rows = rows or {sid: {} for sid in series}

    def stations_answer(params):
        if "code_station" in params:
            sid = params["code_station"]
            return {
                "data": [{"code_station": sid, "longitude_station": -1.2, "latitude_station": 48.4}]
            }
        return {
            "data": [
                {"code_station": sid, "longitude_station": -1.2, "latitude_station": 48.4, **extra}
                for sid, extra in rows.items()
            ]
        }

    def obs_answer(params):
        data = series.get(params["code_entite"], [])
        low, high = params["date_debut_obs_elab"], params["date_fin_obs_elab"]
        return {
            "data": [
                {"date_obs_elab": d, "resultat_obs_elab": v} for d, v in data if low <= d <= high
            ]
        }

    net.route("/referentiel/stations", stations_answer)
    net.route("/obs_elab", obs_answer)


def test_a_served_value_is_divided_to_the_si_unit_of_its_product(wire, online):
    root, call = online
    # 9 * 1e-3 is not 0.009 in floating point, a division by 1000 is
    assert 9.0 * 1e-3 != 0.009
    hydro_net(wire, {"J000000001": [("2020-01-01", 9.0), ("2020-01-02", 2500.0)]})
    spec = stations.HydrometryHubeau(source="hubeau", station_ids=["J000000001"], product="QmM")
    request = request_of(root, "hydrometry", start=datetime(2020, 1, 1), end=datetime(2020, 1, 2))
    (rec,) = stations.SOURCES["hydrometry_hubeau"](spec, request, call).records
    assert rec.values.tolist() == [0.009, 2.5]
    assert (rec.variable, rec.unit, rec.x, rec.y, rec.crs) == (
        "discharge",
        "m3/s",
        -1.2,
        48.4,
        "EPSG:4326",
    )


@pytest.mark.parametrize(
    ("product", "variable", "unit"),
    [
        ("QmnJ", "discharge", "m3/s"),
        ("QmM", "discharge", "m3/s"),
        ("QINnJ", "discharge", "m3/s"),
        ("QINM", "discharge", "m3/s"),
        ("QIXnJ", "discharge", "m3/s"),
        ("QIXM", "discharge", "m3/s"),
        ("HIXnJ", "water_level", "m"),
        ("HIXM", "water_level", "m"),
    ],
)
def test_the_products_table(product, variable, unit):
    entry = stations.PRODUCTS[product]
    assert (entry.variable, entry.unit, entry.divisor) == (variable, unit, 1000)


def test_a_stage_product_is_stored_in_metres(wire, online):
    root, call = online
    hydro_net(wire, {"J000000001": [("2020-01-01", 1850.0)]})
    spec = stations.HydrometryHubeau(source="hubeau", station_ids=["J000000001"], product="HIXnJ")
    request = request_of(root, "hydrometry", start=datetime(2020, 1, 1), end=datetime(2020, 1, 2))
    (rec,) = stations.SOURCES["hydrometry_hubeau"](spec, request, call).records
    assert (rec.variable, rec.unit, rec.values.tolist()) == ("water_level", "m", [1.85])


def test_a_site_code_gets_the_sensor_suffix_and_an_obs_without_value_is_dropped(wire, online):
    root, call = online
    hydro_net(
        wire,
        {
            "J0000000": [],
            "J000000001": [("2020-01-01", None), ("2020-01-02", "n/a"), ("2020-01-03", 1000.0)],
        },
    )
    spec = stations.HydrometryHubeau(source="hubeau", station_ids=["J0000000"], product="QmnJ")
    request = request_of(root, "hydrometry", start=datetime(2020, 1, 1), end=datetime(2020, 1, 3))
    (rec,) = stations.SOURCES["hydrometry_hubeau"](spec, request, call).records
    assert rec.station_id == "J000000001"
    assert rec.values.tolist() == [1.0]
    assert {p["code_entite"] for p in wire.params("/obs_elab")} == {"J000000001"}


def test_a_window_over_20000_days_is_asked_in_chunks(wire, online):
    root, call = online
    hydro_net(wire, {"J000000001": [("2020-01-01", 5000.0), ("1900-01-01", 1000.0)]})
    spec = stations.HydrometryHubeau(source="hubeau", station_ids=["J000000001"], product="QmnJ")
    request = request_of(root, "hydrometry", start=datetime(1900, 1, 1), end=datetime(2020, 1, 1))
    (rec,) = stations.SOURCES["hydrometry_hubeau"](spec, request, call).records
    chunks = wire.params("/obs_elab")
    assert len(chunks) == 3 and chunks[0]["date_debut_obs_elab"] == "1900-01-01"
    assert rec.values.tolist() == [1.0, 5.0]


def test_a_search_projects_the_box_to_lon_lat_and_keeps_the_stations_that_overlap(wire, online):
    root, call = online
    rows = {
        "J000000001": {"date_ouverture_station": "2000-01-01T00:00:00Z"},
        "J000000002": {
            "date_ouverture_station": "2000-01-01",
            "date_fermeture_station": "2010-01-01",
        },
        "J000000003": {"date_ouverture_station": "2030-01-01"},
        "J000000004": {"date_ouverture_station": "garbage"},
    }
    series = {sid: [("2020-01-01", 1000.0)] for sid in rows}
    hydro_net(wire, series, rows)
    spec = stations.HydrometryHubeau(source="hubeau", product="QmnJ")
    request = request_of(
        root, "hydrometry", bbox=BOX, start=datetime(2020, 1, 1), end=datetime(2020, 1, 2)
    )
    loaded = stations.SOURCES["hydrometry_hubeau"](spec, request, call)
    assert [r.station_id for r in loaded.records] == ["J000000001", "J000000004"]
    sent = next(p for p in wire.params("/referentiel/stations") if "bbox" in p)["bbox"]
    west, south, east, north = (float(v) for v in sent.split(","))
    assert -1.5 < west < east < -1.0 and 48.3 < south < north < 48.5
    off = stations.HydrometryHubeau(source="hubeau", product="QmnJ", require_observations=False)
    loaded = stations.SOURCES["hydrometry_hubeau"](off, request, call)
    assert len(loaded.records) == 4


def test_max_stations_counts_the_stations_kept_not_tried(wire, online):
    root, call = online
    ids = {f"J00000000{i}": {} for i in range(1, 4)}
    hydro_net(
        wire, {"J000000002": [("2020-01-01", 1000.0)], "J000000003": [("2020-01-01", 1000.0)]}, ids
    )
    spec = stations.HydrometryHubeau(source="hubeau", product="QmnJ", max_stations=1)
    request = request_of(
        root, "hydrometry", bbox=BOX, start=datetime(2020, 1, 1), end=datetime(2020, 1, 2)
    )
    with pytest.warns(UserWarning, match=r"1 station\(s\) .* dropped"):
        loaded = stations.SOURCES["hydrometry_hubeau"](spec, request, call)
    assert [r.station_id for r in loaded.records] == ["J000000002"]
    assert loaded.dropped == (
        "J000000001: returned no QmnJ observation between 2020-01-01 and 2020-01-02",
    )


def test_max_stations_caps_the_named_stations_as_the_v2_cache_path_did():
    spec = stations.HydrometryHubeau(source="hubeau", station_ids=["A", "B", "C"], max_stations=2)
    assert spec.station_ids == ["A", "B"]


def test_the_fallback_radius_grows_the_box_once(wire, online):
    root, call = online
    seen: list[str] = []

    def answer(params):
        if "bbox" not in params:
            return {
                "data": [
                    {"code_station": "J000000001", "longitude_station": -1, "latitude_station": 48}
                ]
            }
        seen.append(params["bbox"])
        return {"data": [] if len(seen) == 1 else [{"code_station": "J000000001"}]}

    wire.route("/referentiel/stations", answer)
    wire.route("/obs_elab", {"data": [{"date_obs_elab": "2020-01-01", "resultat_obs_elab": 1000}]})
    request = request_of(
        root, "hydrometry", bbox=BOX, start=datetime(2020, 1, 1), end=datetime(2020, 1, 2)
    )
    plain = stations.SOURCES["hydrometry_hubeau"](
        stations.HydrometryHubeau(source="hubeau"), request, call
    )
    assert plain.records == () and len(seen) == 1
    seen.clear()
    wide = stations.HydrometryHubeau(source="hubeau", fallback_search_radius_km=50.0)
    loaded = stations.SOURCES["hydrometry_hubeau"](wide, request, call)
    assert [r.station_id for r in loaded.records] == ["J000000001"]
    first, second = ([float(v) for v in s.split(",")] for s in seen)
    assert (
        second[0] < first[0]
        and second[1] < first[1]
        and second[2] > first[2]
        and second[3] > first[3]
    )


def test_the_stations_outside_the_mask_are_dropped_unless_named(wire, online):
    root, call = online
    locations = {"IN": (-1.196, 48.376), "OUT": (-4.0, 48.6)}

    def answer(params):
        if "code_station" in params:
            lon, lat = locations[params["code_station"]]
            return {
                "data": [
                    {
                        "code_station": params["code_station"],
                        "longitude_station": lon,
                        "latitude_station": lat,
                    }
                ]
            }
        return {"data": [{"code_station": sid} for sid in locations]}

    wire.route("/referentiel/stations", answer)
    wire.route("/obs_elab", {"data": [{"date_obs_elab": "2020-01-01", "resultat_obs_elab": 1000}]})
    mask = box(*BOX)
    window = {"start": datetime(2020, 1, 1), "end": datetime(2020, 1, 2)}
    search = request_of(root, "hydrometry", bbox=BOX, mask=mask, **window)
    spec = stations.HydrometryHubeau(source="hubeau", product="QmnJ")
    with pytest.warns(UserWarning, match=r"outside the mask the watershed dropped: \['OUT'\]"):
        loaded = stations.SOURCES["hydrometry_hubeau"](spec, search, call)
    assert [r.station_id for r in loaded.records] == ["IN"]
    assert loaded.dropped == ("OUT: outside the mask the watershed",)
    named = stations.HydrometryHubeau(source="hubeau", station_ids=["IN", "OUT"], product="QmnJ")
    named_request = request_of(root, "hydrometry", mask=mask, **window)
    loaded = stations.SOURCES["hydrometry_hubeau"](named, named_request, call)
    assert [r.station_id for r in loaded.records] == ["IN", "OUT"]


def test_a_named_station_is_written_to_the_cache_and_answers_offline_next_time(wire, online):
    root, call = online
    hydro_net(wire, {"J000000001": [("2020-01-01", 1001.0), ("2020-01-02", 2500.0)]})
    spec = stations.HydrometryHubeau(source="hubeau", station_ids=["J000000001"], product="QmnJ")
    request = request_of(root, "hydrometry", start=datetime(2020, 1, 1), end=datetime(2020, 1, 2))
    fresh = stations.SOURCES["hydrometry_hubeau"](spec, request, call)
    sent = len(wire.sent)
    offline = Call.bounded(root.parent, hosts=(), data_root=root)
    again = stations.SOURCES["hydrometry_hubeau"](spec, request, offline)
    assert len(wire.sent) == sent
    assert again.records[0].values.tolist() == fresh.records[0].values.tolist() == [1.001, 2.5]
    assert again.records[0].variable == fresh.records[0].variable == "discharge"
    assert (again.records[0].x, again.records[0].y) == (-1.2, 48.4)


def test_piezometry_levels_depths_and_the_location_in_the_geometry(wire, online):
    root, call = online
    rows = [
        {"date_mesure": "2020-01-01", "niveau_nappe_eau": 44.5, "profondeur_nappe": 3.1},
        {"date_mesure": "2020-01-02", "niveau_nappe_eau": 44.4, "profondeur_nappe": 3.2},
    ]
    wire.route(
        "/chroniques", lambda p: {"data": rows if p["date_debut_mesure"].startswith("2020") else []}
    )
    wire.route(
        "/stations", {"data": [{"code_bss": "BSS1", "geometry": {"coordinates": [-1.5, 48.1]}}]}
    )
    request = request_of(root, "piezometry", start=datetime(2019, 6, 1), end=datetime(2020, 3, 1))
    expected = {
        "level": ("groundwater_level", [44.5, 44.4]),
        "depth": ("groundwater_depth", [3.1, 3.2]),
    }
    for product, (variable, values) in expected.items():
        spec = stations.PiezometryHubeau(
            source="hubeau", station_ids=["BSS1"], product=product, force_refresh=True
        )
        (rec,) = stations.SOURCES["piezometry_hubeau"](spec, request, call).records
        assert (rec.variable, rec.unit, rec.values.tolist()) == (variable, "m", values)
        assert (rec.x, rec.y) == (-1.5, 48.1)
    years = {p["date_debut_mesure"][:4] for p in wire.params("/chroniques")}
    assert years == {"2019", "2020"}


def test_piezometry_nearest_keeps_one_station(wire, online):
    root, call = online
    where = {"BSS1": (-1.2, 48.4), "BSS2": (-4.0, 48.6)}

    def stations_answer(params):
        if "code_bss" in params:
            lon, lat = where[params["code_bss"]]
            return {
                "data": [
                    {
                        "code_bss": params["code_bss"],
                        "longitude_station": lon,
                        "latitude_station": lat,
                    }
                ]
            }
        return {"data": [{"code_bss": sid} for sid in where]}

    wire.route("/stations", stations_answer)
    wire.route("/chroniques", {"data": [{"date_mesure": "2020-01-01", "niveau_nappe_eau": 40.0}]})
    spec = stations.PiezometryHubeau(source="hubeau", product="level", nearest=True)
    request = request_of(
        root, "piezometry", bbox=BOX, start=datetime(2020, 1, 1), end=datetime(2020, 1, 2)
    )
    loaded = stations.SOURCES["piezometry_hubeau"](spec, request, call)
    assert [r.station_id for r in loaded.records] == ["BSS1"]


def test_onde_codes_map_to_the_flow_states(wire, online):
    root, call = online
    codes = ["1", "1a", "1f", "2", "3", "4", "zz"]
    observations = [
        {"date_observation": f"2020-01-{i + 1:02d}", "code_ecoulement": c}
        for i, c in enumerate(codes)
    ]

    wire.route("/observations", {"count": len(observations), "data": observations})
    wire.route("/stations", {"data": [{"code_station": "S1", "longitude": -1.3, "latitude": 48.2}]})
    spec = stations.IntermittencyHubeau(source="hubeau", station_ids=["S1"])
    request = request_of(
        root, "intermittency", start=datetime(2020, 1, 1), end=datetime(2020, 1, 31)
    )
    (rec,) = stations.SOURCES["intermittency_hubeau"](spec, request, call).records
    assert rec.values.tolist() == [5, 4, 3, 2, 1]
    assert (rec.variable, rec.unit, rec.x, rec.y) == ("flow_state", "code", -1.3, 48.2)
    (asked,) = wire.params("/observations")
    assert (asked["page"], asked["size"]) == (1, 1000)


def test_onde_search_skips_frozen_stations_and_sends_the_departments(wire, online):
    root, call = online
    wire.route(
        "/stations",
        lambda p: (
            {
                "data": [
                    {"code_station": "S1", "etat_station": "Active"},
                    {"code_station": "S2", "etat_station": "Gelée"},
                    {"code_station": ""},
                ]
            }
            if "bbox" in p
            else {"data": []}
        ),
    )
    wire.route(
        "/observations",
        {"count": 1, "data": [{"date_observation": "2020-01-01", "code_ecoulement": "1"}]},
    )
    spec = stations.IntermittencyHubeau(source="hubeau", code_departement=["35", "56"])
    request = request_of(
        root, "intermittency", bbox=BOX, start=datetime(2020, 1, 1), end=datetime(2020, 1, 31)
    )
    loaded = stations.SOURCES["intermittency_hubeau"](spec, request, call)
    assert [r.station_id for r in loaded.records] == ["S1"]
    assert wire.params("/stations")[0]["code_departement"] == "35,56"


def test_water_quality_gives_one_record_per_parameter_and_filters(wire, online):
    root, call = online
    rows = [
        {
            "date_prelevement": "2020-01-02",
            "libelle_parametre": "pH",
            "resultat": 7.0,
            "symbole_unite": "u",
        },
        {
            "date_prelevement": "2020-01-03",
            "libelle_parametre": "Nitrates",
            "resultat": 12.0,
            "symbole_unite": "mg/L",
        },
        {
            "date_prelevement": "2020-01-04",
            "libelle_parametre": "pH",
            "resultat": 7.4,
            "symbole_unite": "u",
        },
    ]
    wire.route("/analyse_pc", {"data": rows})
    wire.route(
        "/station_pc", {"data": [{"code_station": "W1", "longitude": -1.4, "latitude": 47.6}]}
    )
    request = request_of(
        root, "water_quality", start=datetime(2020, 1, 1), end=datetime(2020, 1, 31)
    )
    spec = stations.WaterQualityHubeau(source="hubeau", station_ids=["W1"])
    both = stations.SOURCES["water_quality_hubeau"](spec, request, call).records
    assert {r.variable: (r.values.size, r.unit) for r in both} == {
        "Nitrates": (1, "mg/L"),
        "pH": (2, "u"),
    }
    assert all((r.x, r.y) == (-1.4, 47.6) for r in both)
    only = stations.WaterQualityHubeau(source="hubeau", station_ids=["W1"], parameters=["NITRATES"])
    (rec,) = stations.SOURCES["water_quality_hubeau"](only, request, call).records
    assert rec.variable == "Nitrates"


def test_water_quality_groundwater_stations_ask_by_code_bss_or_bss_id(wire, online):
    root, call = online
    wire.route(
        "/analyses",
        {
            "data": [
                {
                    "date": "2020-01-05",
                    "nom_param": "Cl",
                    "valeur": "3.5",
                    "nom_unite": "mg/L",
                    "longitude": -1.4,
                    "latitude": 47.6,
                }
            ]
        },
    )
    wire.route("/stations", {"data": []})
    spec = stations.WaterQualityHubeau(
        source="hubeau", site_type="piezometer", station_ids=["07/123", "bss9"]
    )
    request = request_of(
        root, "water_quality", start=datetime(2020, 1, 1), end=datetime(2020, 1, 31)
    )
    records = stations.SOURCES["water_quality_hubeau"](spec, request, call).records
    assert [(r.station_id, r.variable, r.unit) for r in records] == [
        ("07/123", "Cl", "mg/L"),
        ("bss9", "Cl", "mg/L"),
    ]
    assert (records[0].x, records[0].y) == (
        -1.4,
        47.6,
    )  # from the analyses, the station has no entry
    keys = [next(k for k in ("code_bss", "bss_id") if k in p) for p in wire.params("/analyses")]
    assert keys == ["code_bss", "bss_id"]


# -- the gauge area check ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("payload", "area"),
    [
        ({"data": [{"code_site": "J0014010", "surface_bv": 64.45}]}, 64.45),
        ({"data": []}, None),
        ({}, None),
        ({"data": [{"surface_bv": None}]}, None),
        ({"data": [{"surface_bv": "abc"}]}, None),
        ({"data": [{"surface_bv": 0}]}, None),
    ],
)
def test_the_published_area_comes_from_the_site_of_the_station(wire, online, payload, area):
    _, call = online
    wire.route("/referentiel/sites", payload)
    assert stations.published_area_km2(call, "J001401001") == area
    assert wire.params("/referentiel/sites")[0]["code_site"] == "J0014010"


def test_a_host_the_call_refuses_gives_no_area(scratch):
    call = Call.bounded(scratch, hosts=(), data_root=scratch)
    assert stations.check_gauge_area(call, "J001401001", 64.6) is None


def test_an_unreachable_service_gives_no_area(wire, online):
    _, call = online
    wire.route(
        "/referentiel/sites", lambda p: (_ for _ in ()).throw(DataError("down", code="E204"))
    )
    assert stations.published_area_km2(call, "J001401001") is None


@pytest.mark.parametrize(("delineated", "warns"), [(64.61, False), (96.5, True)])
def test_the_gauge_area_gap_warns_only_beyond_twenty_percent(wire, online, delineated, warns):
    _, call = online
    wire.route("/referentiel/sites", {"data": [{"surface_bv": 64.45}]})
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        gap = stations.check_gauge_area(call, "J001401001", delineated)
    assert gap == pytest.approx((delineated - 64.45) / 64.45)
    assert bool(caught) is warns


@pytest.mark.parametrize(
    ("gauge", "area"), [(None, 64.0), ("NANCON", 64.0), ("J001401001", None), ("J001401001", 0.0)]
)
def test_the_gauge_area_check_is_skipped_without_a_hub_eau_gauge_or_an_area(
    wire, online, gauge, area
):
    _, call = online
    assert stations.check_gauge_area(call, gauge, area) is None
    assert wire.sent == []


# -- files: the v2 values ---------------------------------------------------------------------------------


def read_file(name, variable, path, ids, period=None, **spec_keys):
    spec = stations.StationFile(source="file", path=path, station_ids=ids, **spec_keys)
    start, end = period or (None, None)
    request = Request(variable, Path("."), start=start, end=end)
    return stations.SOURCES[name](spec, request, Call.local("."))


# case: variable, folder or file, ids, period, then per station (n, sum, first three, last, file, unit)
FILES = {
    "nancon": (
        "hydrometry",
        "hydrometry/hydrometry_custom_NANCON_19820201_20220125_D.csv",
        ["NANCON"],
        None,
        {
            "NANCON": (
                14604,
                9632.429,
                [1.275, 1.258, 1.223],
                0.687,
                "hydrometry_custom_NANCON_19820201_20220125_D.csv",
            )
        },
    ),
    "litres": (
        "hydrometry",
        "hydrometry",
        ["CANUT_LS"],
        ((1990, 1, 1), (1990, 12, 31)),
        {
            "CANUT_LS": (
                365,
                40.50300000000001,
                [0.055, 0.053, 0.05],
                0.139,
                "hydrometry_custom_CANUT_LS_19900101_19901231_D.csv",
            )
        },
    ),
    "constant": (
        "hydrometry",
        "hydrometry",
        ["CONST01"],
        ((1990, 1, 1), (1992, 12, 31)),
        {
            "CONST01": (
                1096,
                46.032,
                [0.042, 0.042, 0.042],
                0.042,
                "hydrometry_custom_CONST01_19900101_19921231_D.csv",
            )
        },
    ),
    "piezometry": (
        "piezometry",
        "piezometry",
        ["PIEZO01", "PIEZO_CM"],
        ((1990, 1, 1), (1992, 12, 31)),
        {
            "PIEZO01": (
                1096,
                47682.42,
                [44.66, 44.59, 44.72],
                44.58,
                "piezometry_custom_PIEZO01_19900101_19921231_D.csv",
            ),
            "PIEZO_CM": (
                365,
                15879.27,
                [44.5, 44.56, 44.84],
                44.64,
                "piezometry_custom_PIEZO_CM_19900101_19901231_D.csv",
            ),
        },
    ),
    "water_quality": (
        "water_quality",
        "water_quality",
        ["WQ_NO3", "WQ_UGL"],
        ((1990, 1, 1), (1992, 12, 31)),
        {
            "WQ_NO3": (
                1096,
                27485.800000000003,
                [38.9, 37.8, 39.5],
                37.8,
                "waterquality_custom_WQ_NO3_19900101_19921231_D.csv",
            ),
            "WQ_UGL": (
                365,
                9078.506000000001,
                [38.363, 39.367, 37.01],
                36.389,
                "waterquality_custom_WQ_UGL_19900101_19901231_D.csv",
            ),
        },
    ),
}


@needs_examples
@pytest.mark.parametrize("case", list(FILES))
def test_file_chronicles_read_to_the_v2_values(case):
    variable, path, ids, period, expected = FILES[case]
    when = None if period is None else (datetime(*period[0]), datetime(*period[1]))
    loaded = read_file(f"{variable}_file", variable, EXAMPLES / path, ids, when)
    assert [r.station_id for r in loaded.records] == list(expected)
    for rec in loaded.records:
        count, total, first, last, name = expected[rec.station_id]
        assert rec.values.size == rec.stamps.size == count
        assert rec.values.sum() == total
        assert list(rec.values[:3]) == first and rec.values[-1] == last
        assert rec.path.name == name and rec.source == "file"
        assert (
            rec.unit == {"hydrometry": "m3/s", "piezometry": "m", "water_quality": "mg/L"}[variable]
        )
    assert [p.name for p in loaded.files[-1:]] == [
        {
            "hydrometry": "hydrometry_custom_LOC.csv",
            "piezometry": "piezometry_custom_LOC.csv",
            "water_quality": "waterquality_custom_LOC.csv",
        }[variable]
    ]


@needs_examples
def test_the_example_04_gauge_equals_the_observed_series_of_the_oracle():
    pd = pytest.importorskip("pandas")
    if not ORACLE.is_file():
        pytest.skip("the oracle is not on this machine")
    table = pd.read_parquet(ORACLE)
    observed = table[(table.source == "observed") & (table.station_id == "NANCON")]
    variable, path, ids, _, _ = FILES["nancon"]
    (rec,) = read_file("hydrometry_file", variable, EXAMPLES / path, ids).records
    assert np.array_equal(rec.values, observed["value"].to_numpy(dtype=float))
    assert rec.variable == "discharge"


@needs_examples
def test_the_unit_of_a_station_and_its_place_come_from_the_location_file():
    (rec,) = read_file(
        "hydrometry_file",
        "hydrometry",
        EXAMPLES / "hydrometry",
        ["NANCON"],
        ((1982, 2, 1), (1982, 2, 28)),
    ).records
    assert (rec.x, rec.y, rec.crs) == (389285.910, 6816518.749, "EPSG:2154")


# -- files: the chronicle choice, the units, the dates --------------------------------------------


def folder_of(
    scratch: Path, ids, files: dict[str, str], unit="mm/day", variable="recharge"
) -> Path:
    folder = scratch / variable
    folder.mkdir()
    rows = "".join(f"{sid},389285.9,6816518.7,EPSG:2154,{unit}\n" for sid in ids)
    (folder / f"{variable}_custom_LOC.csv").write_text("id,x,y,crs,unit\n" + rows)
    for name, text in files.items():
        (folder / name).write_text("datetime,value\n" + text)
    return folder


MONTHLY = "recharge_custom_NANCON_20000101_20021231_M.csv"
DAILY = "recharge_custom_NANCON_20000101_20021231_D.csv"
REA = "recharge_custom_NANCON_REA_19900101_20201231_D.csv"
SIM2 = "recharge_custom_NANCON_SIM2_20000101_20021231_M.csv"
OLD = "recharge_custom_NANCON_19900101_20241231_D.csv"
LATE = "recharge_custom_NANCON_20010101_20251231_D.csv"
TWO = "2000-01-31,{0}\n2000-02-29,{0}\n"


def read_recharge(folder: Path, ids, period=None):
    spec = stations.StationFile(source="file", path=folder, station_ids=ids)
    start, end = period or (None, None)
    return chronicles.read_chronicles(
        spec,
        Request("recharge", folder, start=start, end=end),
        Call.local("."),
        variable="recharge",
        unit="mm/day",
    )


@pytest.mark.parametrize(
    ("ids", "files", "station", "read"),
    [
        (("NANCON",), {MONTHLY: 1.0, REA: 2.0, SIM2: 3.0}, "NANCON", MONTHLY),
        (("NANCON", "NANCON_REA"), {MONTHLY: 1.0, REA: 2.0}, "NANCON_REA", REA),
        (
            ("NANCON",),
            {"recharge_custom_NANCON_D.csv": 4.0},
            "NANCON",
            "recharge_custom_NANCON_D.csv",
        ),
        (("NANCON",), {"recharge_custom_NANCON.csv": 5.0}, "NANCON", "recharge_custom_NANCON.csv"),
        (
            ("NANCON",),
            {"recharge_file_NANCON_20000101_20021231_M.csv": 6.0},
            "NANCON",
            "recharge_file_NANCON_20000101_20021231_M.csv",
        ),
    ],
)
def test_a_folder_reads_the_one_chronicle_of_the_station(scratch, ids, files, station, read):
    folder = folder_of(scratch, ids, {name: TWO.format(v) for name, v in files.items()})
    (rec,) = read_recharge(folder, [station]).records
    assert rec.path.name == read


@pytest.mark.parametrize(
    ("start", "end", "read"),
    [
        ((2000, 1, 1), (2002, 12, 31), DAILY),
        ((1995, 1, 1), (2002, 12, 31), OLD),
    ],
)
def test_a_folder_reads_the_chronicle_that_covers_the_run(scratch, start, end, read):
    folder = folder_of(scratch, ("NANCON",), {n: TWO.format(1.0) for n in (OLD, DAILY, LATE)})
    (rec,) = read_recharge(folder, ["NANCON"], (datetime(*start), datetime(*end))).records
    assert rec.path.name == read


def test_the_finest_step_is_read_among_chronicles_of_the_same_dates(scratch):
    folder = folder_of(
        scratch,
        ("NANCON",),
        {MONTHLY: TWO.format(1.0), DAILY: "".join(f"2000-01-{d:02d},2.0\n" for d in range(1, 4))},
    )
    (rec,) = read_recharge(
        folder, ["NANCON"], (datetime(2000, 1, 1), datetime(2002, 12, 31))
    ).records
    assert rec.path.name == DAILY


def test_a_named_chronicle_is_read_with_the_location_file_of_its_folder(scratch):
    folder = folder_of(scratch, ("NANCON",), {MONTHLY: TWO.format(1.0), DAILY: TWO.format(2.0)})
    loaded = read_recharge(folder / MONTHLY, None)
    (rec,) = loaded.records
    assert (rec.station_id, rec.values.tolist()) == ("NANCON", [1.0, 1.0])
    assert [p.name for p in loaded.files] == [MONTHLY, "recharge_custom_LOC.csv"]
    assert chronicles.frequency_of(rec.path.name) == "M"


@pytest.mark.parametrize(
    ("name", "default", "freq"),
    [
        (MONTHLY, "D", "M"),
        ("recharge_custom_NANCON.csv", "D", "D"),
        ("nancon.csv", "irregular", "irregular"),
    ],
)
def test_the_frequency_comes_from_the_name(name, default, freq):
    assert chronicles.frequency_of(name, default) == freq


def test_a_chronicle_name_is_split_in_its_parts():
    parsed = chronicles.parse_chronicle_name("hydrometry_hubeau_J001401001_20150101_20201231_D.csv")
    assert parsed == {
        "type": "hydrometry",
        "source": "hubeau",
        "id": "J001401001",
        "start": "20150101",
        "end": "20201231",
        "freq": "D",
        "ext": "csv",
    }
    assert chronicles.parse_chronicle_name("hydrometry_hubeau_LOC.csv") is None


def test_a_chronicle_of_one_row_is_a_constant_over_the_run(scratch):
    folder = folder_of(scratch, ("NANCON",), {"recharge_custom_NANCON.csv": "2000-01-01,3.0\n"})
    period = (datetime(2000, 1, 1), datetime(2000, 1, 10))
    (rec,) = read_recharge(folder, ["NANCON"], period).records
    assert rec.values.tolist() == [3.0] * 10
    assert (
        str(rec.stamps[0]) == "2000-01-01T00:00:00" and str(rec.stamps[-1]) == "2000-01-10T00:00:00"
    )
    (alone,) = read_recharge(folder, ["NANCON"]).records
    assert alone.values.tolist() == [3.0]


def test_flow_codes_are_clamped_to_integers_one_to_five_and_never_expanded(scratch):
    folder = folder_of(
        scratch,
        ("S1",),
        {
            "intermittency_custom_S1_20200101_20200104_D.csv": "2020-01-01,0\n2020-01-02,1\n2020-01-03,3\n2020-01-04,7\n"
        },
        unit="code",
        variable="intermittency",
    )
    loaded = read_file(
        "intermittency_file", "intermittency", folder, ["S1"], ((2020, 1, 1), (2020, 1, 31))
    )
    (rec,) = loaded.records
    assert rec.values.tolist() == [1.0, 1.0, 3.0, 5.0]
    assert (rec.unit, rec.variable) == ("code", "flow_state")


def test_an_aware_stamp_is_converted_to_utc_then_made_naive(scratch):
    # 12:00 at +02:00 is 10:00 UTC. The v2 kept the wall clock, 12:00.
    text = (
        "2020-06-01T12:00:00+02:00,1.0\n2020-06-02T12:00:00Z,2.0\n2020-06-03T00:30:00-03:00,3.0\n"
    )
    folder = folder_of(scratch, ("S1",), {"recharge_custom_S1.csv": text})
    (rec,) = read_recharge(folder, ["S1"]).records
    assert [str(s) for s in rec.stamps] == [
        "2020-06-01T10:00:00",
        "2020-06-02T12:00:00",
        "2020-06-03T03:30:00",
    ]


def test_a_unix_stamp_in_milliseconds_is_read(scratch):
    folder = folder_of(scratch, ("S1",), {"recharge_custom_S1.csv": "1591012800000,1.0\n"})
    (rec,) = read_recharge(folder, ["S1"]).records
    assert str(rec.stamps[0]) == "2020-06-01T12:00:00"


def test_the_unit_of_the_location_file_wins_and_a_missing_one_takes_source_unit(scratch):
    loc = scratch / "loc"
    loc.mkdir()
    (loc / "recharge_custom_LOC.csv").write_text("id,x,y,crs\nA,1,2,EPSG:2154\n")
    (loc / "recharge_custom_A.csv").write_text("datetime,value\n2000-01-01,86.4\n2000-01-02,8.64\n")
    spec = stations.StationFile(source="file", path=loc, source_unit="mm/day")
    request = Request("recharge", loc)
    with pytest.warns(UserWarning, match="no unit in its location file"):
        (rec,) = chronicles.read_chronicles(
            spec, request, Call.local("."), variable="recharge", unit="mm/day"
        ).records
    assert rec.values.tolist() == [86.4, 8.64]
    other = stations.StationFile(source="file", path=loc, source_unit="mm/s")
    with pytest.warns(UserWarning, match="read in mm/s"):
        (rec,) = chronicles.read_chronicles(
            other, request, Call.local("."), variable="recharge", unit="mm/day"
        ).records
    assert rec.values.tolist() == pytest.approx([86.4 * 86400, 8.64 * 86400])


def test_a_column_name_of_the_spec_replaces_the_default(scratch):
    folder = folder_of(scratch, ("S1",), {})
    (folder / "recharge_custom_S1.csv").write_text("timestamp,flow\n2020-01-01,4.0\n")
    spec = stations.StationFile(
        source="file", path=folder, col_datetime="timestamp", col_value="flow"
    )
    (rec,) = chronicles.read_chronicles(
        spec, Request("recharge", folder), Call.local("."), variable="recharge", unit="mm/day"
    ).records
    assert rec.values.tolist() == [4.0]


def test_a_location_file_in_a_vector_format_gives_the_geometry_and_its_crs(scratch):
    import geopandas as gpd
    from shapely.geometry import Point

    folder = scratch / "vec"
    folder.mkdir()
    frame = gpd.GeoDataFrame(
        {"id": ["V1"], "unit": ["mm/day"]}, geometry=[Point(300000.0, 6800000.0)], crs="EPSG:2154"
    )
    frame.to_file(folder / "recharge_custom_LOC.gpkg", driver="GPKG")
    (folder / "recharge_custom_V1.csv").write_text("datetime,value\n2020-01-01,1.0\n")
    loaded = read_recharge(folder, ["V1"])
    (rec,) = loaded.records
    assert (rec.x, rec.y, rec.crs) == (300000.0, 6800000.0, "EPSG:2154")
    assert loaded.files[-1].name == "recharge_custom_LOC.gpkg"


def test_the_mask_drops_the_stations_outside_it_unless_they_are_named(scratch):
    folder = scratch / "mask"
    folder.mkdir()
    (folder / "recharge_custom_LOC.csv").write_text(
        "id,x,y,crs,unit\nIN,390000,6816000,EPSG:2154,mm/day\nOUT,100000,6700000,EPSG:2154,mm/day\n"
    )
    for sid in ("IN", "OUT"):
        (folder / f"recharge_custom_{sid}.csv").write_text("datetime,value\n2020-01-01,1.0\n")
    mask = box(*BOX)
    request = Request("recharge", folder, crs="EPSG:2154", mask=mask)
    spec = stations.StationFile(source="file", path=folder)
    with pytest.warns(UserWarning, match=r"outside the mask the watershed dropped: \['OUT'\]"):
        loaded = chronicles.read_chronicles(
            spec, request, Call.local("."), variable="recharge", unit="mm/day"
        )
    assert [r.station_id for r in loaded.records] == ["IN"]
    assert loaded.dropped == ("OUT: outside the mask the watershed",)
    named = stations.StationFile(source="file", path=folder, station_ids=["IN", "OUT"])
    kept = chronicles.read_chronicles(
        named, request, Call.local("."), variable="recharge", unit="mm/day"
    )
    assert [r.station_id for r in kept.records] == ["IN", "OUT"]


# -- the options ---------------------------------------------------------------------------------------


def test_the_sources_and_sections_of_the_module():
    assert sorted(stations.SOURCES) == [
        "hydrometry_file",
        "hydrometry_hubeau",
        "intermittency_file",
        "intermittency_hubeau",
        "piezometry_file",
        "piezometry_hubeau",
        "water_quality_file",
        "water_quality_hubeau",
    ]
    assert sorted(stations.SECTIONS) == [
        "hydrometry",
        "intermittency",
        "piezometry",
        "water_quality",
    ]


def test_a_section_picks_the_options_class_of_each_source_by_its_name():
    section = stations.SECTIONS["hydrometry"].model_validate(
        {
            "date_start": "2015-01-01",
            "date_end": "2020-12-31",
            "sources": [
                {"source": "hubeau", "station_ids": ["J001401001"], "product": "QixM"},
                {"source": "file", "path": "data/hydrometry"},
            ],
        }
    )
    hubeau, file = section.sources
    assert isinstance(hubeau, stations.HydrometryHubeau) and hubeau.product == "QIXM"
    assert isinstance(file, stations.StationFile) and file.default_crs == "EPSG:4326"


@needs_examples
def test_a_cached_read_does_not_need_the_example_data_to_be_writable(cached: Path):
    # The replay leaves the folder as it found it, sidecars included.
    sidecars = sorted(p.read_bytes() for p in (cached / "hydrometry").glob("*.json"))
    spec = stations.HydrometryHubeau(source="hubeau", station_ids=["J001401001"], product="QmnJ")
    call = Call.bounded(cached.parent, hosts=(), data_root=cached)
    stations.SOURCES["hydrometry_hubeau"](spec, request_of(cached, "hydrometry"), call)
    assert sorted(p.read_bytes() for p in (cached / "hydrometry").glob("*.json")) == sidecars
