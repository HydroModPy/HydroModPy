"""Laws of the station series: SI conversion, windows, masks, codes, the gauge check.

Nothing opens the network: the Hub'Eau requests go through a fake `requests.Session.request`,
the file sources read folders built in the scratch. Each test states the law it checks
and computes its expected value from that law.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st
from shapely.geometry import box

from hydromodpy.call import Call
from hydromodpy.data import chronicles, stations
from hydromodpy.data.source import Request, convert
from hydromodpy.errors import DataError

BOX = (385087.5, 6814387.5, 396862.5, 6827287.5)  # a box in EPSG:2154
START, END = datetime(2020, 1, 1), datetime(2020, 1, 31)
HUBEAU = ("hubeau.eaufrance.fr",)


def request_of(
    root: Path, variable: str, *, start=START, end=END, bbox=None, mask=None, crs="EPSG:2154"
) -> Request:
    return Request(variable, root / variable, bbox=bbox, crs=crs, mask=mask, start=start, end=end)


# -- a fake wire for the Hub'Eau requests -------------------------------------------------------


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
    net: Wire,
    series: dict[str, list[tuple[str, float]]],
    places: dict[str, tuple[float, float]] | None = None,
):
    """A referential of stations with a place each, and their daily observations."""
    places = places or {sid: (-1.2, 48.4) for sid in series}

    def stations_answer(params):
        if "code_station" in params:
            lon, lat = places[params["code_station"]]
            return {
                "data": [
                    {
                        "code_station": params["code_station"],
                        "longitude_station": lon,
                        "latitude_station": lat,
                    }
                ]
            }
        return {
            "data": [
                {"code_station": sid, "longitude_station": lon, "latitude_station": lat}
                for sid, (lon, lat) in places.items()
            ]
        }

    def obs_answer(params):
        low, high = params["date_debut_obs_elab"], params["date_fin_obs_elab"]
        data = series.get(params["code_entite"], [])
        return {
            "data": [
                {"date_obs_elab": d, "resultat_obs_elab": v} for d, v in data if low <= d <= high
            ]
        }

    net.route("/referentiel/stations", stations_answer)
    net.route("/obs_elab", obs_answer)


# -- SI units -------------------------------------------------------------------------------------


@given(
    value=st.floats(min_value=0.0, max_value=1e9, width=64),
    factor=st.sampled_from([1e-3, 1e-6, 1.0]),
)
def test_a_served_value_converted_to_si_and_back_gives_the_input(value, factor):
    si = value * factor
    assert convert(si, "m3/s" if factor == 1e-3 else "m", "m3/s" if factor == 1e-3 else "m") == si
    # the inverse conversion returns the served value within one ulp
    back = si / factor
    assert back == pytest.approx(value, rel=1e-15)


@pytest.mark.parametrize(
    ("code", "variable", "unit"),
    [
        ("QmnJ", "discharge", "m3/s"),
        ("QIXM", "discharge", "m3/s"),
        ("HIXnJ", "water_level", "m"),
        ("HIXM", "water_level", "m"),
    ],
)
def test_each_product_reaches_its_si_unit(code, variable, unit):
    product = stations.PRODUCTS[code]
    assert (product.variable, product.unit) == (variable, unit)
    # 1000 of the served unit is exactly 1 SI unit
    assert 1000.0 * product.factor == 1.0


def test_a_served_discharge_is_converted_by_one_factor(wire, online):
    root, call = online
    hydro_net(wire, {"J000000001": [("2020-01-01", 9000.0), ("2020-01-02", 2500.0)]})
    spec = stations.DischargeHubeau(source="hubeau", stations=["J000000001"], product="QmM")
    request = request_of(root, "discharge", start=datetime(2020, 1, 1), end=datetime(2020, 1, 2))
    (rec,) = stations.SOURCES["discharge_hubeau"](spec, request, call).records
    assert rec.values.tolist() == [9.0, 2.5]  # l/s to m3/s
    assert (rec.variable, rec.unit) == ("discharge", "m3/s")
    assert (rec.x, rec.y, rec.crs) == (-1.2, 48.4, "EPSG:4326")


# -- the window -----------------------------------------------------------------------------------


def test_a_window_keeps_only_the_samples_inside_it(wire, online):
    root, call = online
    hydro_net(
        wire,
        {"J000000001": [("2019-12-31", 1000.0), ("2020-01-05", 2000.0), ("2020-02-01", 3000.0)]},
    )
    spec = stations.DischargeHubeau(source="hubeau", stations=["J000000001"], product="QmnJ")
    request = request_of(root, "discharge", start=datetime(2020, 1, 1), end=datetime(2020, 1, 31))
    (rec,) = stations.SOURCES["discharge_hubeau"](spec, request, call).records
    assert rec.values.tolist() == [2.0]  # the service is asked only inside the window
    assert str(rec.stamps[0])[:10] == "2020-01-05"
    (asked,) = wire.params("/obs_elab")
    assert (asked["date_debut_obs_elab"], asked["date_fin_obs_elab"]) == (
        "2020-01-01",
        "2020-01-31",
    )


# -- the mask -------------------------------------------------------------------------------------


def test_the_mask_keeps_exactly_the_stations_inside_the_polygon(wire, online):
    root, call = online
    places = {"IN": (-1.196, 48.376), "OUT": (-4.0, 48.6)}
    hydro_net(wire, {sid: [("2020-01-01", 1000.0)] for sid in places}, places)
    mask = box(*BOX)
    search = request_of(root, "discharge", bbox=BOX, mask=mask)
    spec = stations.DischargeHubeau(source="hubeau", product="QmnJ")
    with pytest.warns(UserWarning, match="outside the mask"):
        loaded = stations.SOURCES["discharge_hubeau"](spec, search, call)
    assert [r.station_id for r in loaded.records] == ["IN"]
    assert loaded.dropped == ("OUT: outside the mask the watershed",)
    # a named station is kept even outside the mask
    named = stations.DischargeHubeau(source="hubeau", stations=["IN", "OUT"], product="QmnJ")
    loaded = stations.SOURCES["discharge_hubeau"](
        named, request_of(root, "discharge", mask=mask), call
    )
    assert [r.station_id for r in loaded.records] == ["IN", "OUT"]


# -- the search -----------------------------------------------------------------------------------


def test_a_search_projects_the_box_to_wgs84(wire, online):
    root, call = online
    hydro_net(wire, {"J000000001": [("2020-01-01", 1000.0)]})
    spec = stations.DischargeHubeau(source="hubeau", product="QmnJ")
    request = request_of(root, "discharge", bbox=BOX)
    stations.SOURCES["discharge_hubeau"](spec, request, call)
    sent = next(p for p in wire.params("/referentiel/stations") if "bbox" in p)["bbox"]
    west, south, east, north = (float(v) for v in sent.split(","))
    assert -1.5 < west < east < -1.0 and 48.3 < south < north < 48.5  # the box is in degrees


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
    request = request_of(root, "discharge", bbox=BOX)
    plain = stations.SOURCES["discharge_hubeau"](
        stations.DischargeHubeau(source="hubeau"), request, call
    )
    assert plain.records == () and len(seen) == 1
    seen.clear()
    wide = stations.DischargeHubeau(source="hubeau", search_radius="50 km")
    loaded = stations.SOURCES["discharge_hubeau"](wide, request, call)
    assert [r.station_id for r in loaded.records] == ["J000000001"]
    first, second = ([float(v) for v in s.split(",")] for s in seen)
    assert (
        second[0] < first[0]
        and second[1] < first[1]
        and second[2] > first[2]
        and second[3] > first[3]
    )


def test_the_nearest_station_is_the_closest_one(wire, online):
    root, call = online
    places = {"BSS1": (-1.2, 48.4), "BSS2": (-4.0, 48.6)}

    def stations_answer(params):
        if "code_bss" in params:
            lon, lat = places[params["code_bss"]]
            return {
                "data": [
                    {
                        "code_bss": params["code_bss"],
                        "longitude_station": lon,
                        "latitude_station": lat,
                    }
                ]
            }
        return {"data": [{"code_bss": sid} for sid in places]}

    wire.route("/stations", stations_answer)
    wire.route("/chroniques", {"data": [{"date_mesure": "2020-01-01", "niveau_nappe_eau": 40.0}]})
    spec = stations.GroundwaterLevelHubeau(source="hubeau", product="level", nearest=True)
    request = request_of(root, "groundwater_level", bbox=BOX)
    loaded = stations.SOURCES["groundwater_level_hubeau"](spec, request, call)
    assert [r.station_id for r in loaded.records] == ["BSS1"]  # the box centre is near BSS1


def test_the_great_circle_distance_scales_with_the_latitude():
    # one degree of latitude is the meridian arc; one degree of longitude shrinks by cos(lat)
    import math

    meridian_km = stations.haversine_km(0.0, 0.0, 0.0, 1.0)
    assert meridian_km == pytest.approx(111.195, rel=1e-3)  # mean Earth radius, 6371008.8 m
    assert stations.haversine_km(0.0, 48.0, 1.0, 48.0) == pytest.approx(
        meridian_km * math.cos(math.radians(48.0)), rel=1e-3
    )


def test_max_stations_keeps_the_first_stations_with_data(wire, online):
    root, call = online
    ids = [f"J00000000{i}" for i in range(1, 4)]
    places = {sid: (-1.2, 48.4) for sid in ids}
    hydro_net(
        wire,
        {"J000000002": [("2020-01-01", 1000.0)], "J000000003": [("2020-01-01", 1000.0)]},
        places,
    )
    spec = stations.DischargeHubeau(source="hubeau", product="QmnJ", max_stations=1)
    request = request_of(root, "discharge", bbox=BOX)
    with pytest.warns(UserWarning, match="dropped"):
        loaded = stations.SOURCES["discharge_hubeau"](spec, request, call)
    assert [r.station_id for r in loaded.records] == ["J000000002"]


def test_a_site_code_gets_the_sensor_suffix_and_an_obs_without_value_is_dropped(wire, online):
    root, call = online
    hydro_net(
        wire, {"J000000001": [("2020-01-01", None), ("2020-01-02", "n/a"), ("2020-01-03", 1000.0)]}
    )
    spec = stations.DischargeHubeau(source="hubeau", stations=["J0000000"], product="QmnJ")
    request = request_of(root, "discharge", start=datetime(2020, 1, 1), end=datetime(2020, 1, 3))
    (rec,) = stations.SOURCES["discharge_hubeau"](spec, request, call).records
    assert rec.station_id == "J000000001" and rec.values.tolist() == [1.0]


# -- the four chains ------------------------------------------------------------------------------


def test_groundwater_level_reads_the_level_or_the_depth_in_metres(wire, online):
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
    request = request_of(
        root, "groundwater_level", start=datetime(2019, 6, 1), end=datetime(2020, 3, 1)
    )
    for product, variable, values in (
        ("level", "groundwater_level", [44.5, 44.4]),
        ("depth", "groundwater_depth", [3.1, 3.2]),
    ):
        spec = stations.GroundwaterLevelHubeau(
            source="hubeau", stations=["BSS1"], product=product, refresh=True
        )
        (rec,) = stations.SOURCES["groundwater_level_hubeau"](spec, request, call).records
        assert (rec.variable, rec.unit, rec.values.tolist()) == (variable, "m", values)
        assert (rec.x, rec.y) == (-1.5, 48.1)
    years = {p["date_debut_mesure"][:4] for p in wire.params("/chroniques")}
    assert years == {"2019", "2020"}  # the chronicle is asked year by year


def test_onde_codes_map_to_the_flow_states_and_unknown_codes_are_skipped(wire, online):
    root, call = online
    codes = ["1", "1a", "1f", "2", "3", "4", "zz"]
    observations = [
        {"date_observation": f"2020-01-{i + 1:02d}", "code_ecoulement": c}
        for i, c in enumerate(codes)
    ]
    wire.route("/observations", {"count": len(observations), "data": observations})
    wire.route("/stations", {"data": [{"code_station": "S1", "longitude": -1.3, "latitude": 48.2}]})
    spec = stations.FlowStateHubeau(source="hubeau", stations=["S1"])
    request = request_of(root, "flow_state", start=datetime(2020, 1, 1), end=datetime(2020, 1, 31))
    (rec,) = stations.SOURCES["flow_state_hubeau"](spec, request, call).records
    assert rec.values.tolist() == [
        5,
        4,
        3,
        2,
        1,
    ]  # codes 1..3 map to 5..1, "4" and "zz" are skipped
    assert (rec.variable, rec.unit) == ("flow_state", "code")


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
    request = request_of(root, "water_quality")
    spec = stations.WaterQualityHubeau(source="hubeau", stations=["W1"])
    both = stations.SOURCES["water_quality_hubeau"](spec, request, call).records
    assert {r.variable: (r.values.size, r.unit) for r in both} == {
        "Nitrates": (1, "mg/L"),
        "pH": (2, "u"),
    }
    only = stations.WaterQualityHubeau(source="hubeau", stations=["W1"], parameters=["NITRATES"])
    (rec,) = stations.SOURCES["water_quality_hubeau"](only, request, call).records
    assert rec.variable == "Nitrates"


# -- the gauge area check --------------------------------------------------------------------------


def test_the_gauge_area_gap_warns_only_beyond_the_threshold(wire, online):
    _, call = online
    wire.route("/referentiel/sites", {"data": [{"surface_bv": 64.45}]})
    with pytest.warns(UserWarning, match="disagrees with the gauge"):
        gap = stations.check_gauge_area(call, "J001401001", 96.5)
    assert gap == pytest.approx((96.5 - 64.45) / 64.45)
    import warnings

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        gap = stations.check_gauge_area(call, "J001401001", 64.61)
    assert gap == pytest.approx((64.61 - 64.45) / 64.45) and not caught


@pytest.mark.parametrize(
    ("gauge", "area"), [(None, 64.0), ("NANCON", 64.0), ("J001401001", None), ("J001401001", 0.0)]
)
def test_the_gauge_area_check_is_skipped_without_a_hub_eau_gauge_or_an_area(
    wire, online, gauge, area
):
    _, call = online
    assert stations.check_gauge_area(call, gauge, area) is None
    assert wire.sent == []


def test_the_site_of_a_station_drops_the_sensor_suffix():
    assert stations.site_of_station("J001401001") == "J0014010"
    assert stations.site_of_station("J0014010") == "J0014010"


# -- files: the chronicle reader laws --------------------------------------------------------------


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


def read_recharge(folder: Path, ids, period=None, **keys):
    spec = stations.StationFile(source="file", path=folder, stations=ids, **keys)
    start, end = period or (None, None)
    return chronicles.read_chronicles(
        spec,
        Request("recharge", folder, start=start, end=end),
        Call.local("."),
        variable="recharge",
        unit="mm/day",
    )


def test_a_series_in_a_source_unit_is_converted_to_the_internal_unit(scratch):
    # 1 mm/day is 1/86400 mm/s: the conversion to the internal unit is exact
    folder = folder_of(
        scratch,
        ("A",),
        {"recharge_custom_A.csv": f"2020-01-01,{1.0 / 86400}\n2020-01-02,{0.1 / 86400}\n"},
        unit="mm/s",
    )
    (rec,) = read_recharge(folder, ["A"]).records
    assert rec.values.tolist() == pytest.approx([1.0, 0.1], rel=1e-12)
    assert rec.unit == "mm/day"


def test_the_mask_of_a_file_source_keeps_exactly_the_stations_inside(scratch):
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
    loaded = chronicles.read_chronicles(
        spec, request, Call.local("."), variable="recharge", unit="mm/day"
    )
    assert "outside the mask" in " ".join(loaded.warnings)
    assert [r.station_id for r in loaded.records] == ["IN"]
    named = stations.StationFile(source="file", path=folder, stations=["IN", "OUT"])
    kept = chronicles.read_chronicles(
        named, request, Call.local("."), variable="recharge", unit="mm/day"
    )
    assert [r.station_id for r in kept.records] == ["IN", "OUT"]


def test_a_one_row_chronicle_is_a_constant_over_the_whole_run(scratch):
    folder = folder_of(scratch, ("NANCON",), {"recharge_custom_NANCON.csv": "2000-01-01,3.0\n"})
    period = (datetime(2000, 1, 1), datetime(2000, 1, 10))
    (rec,) = read_recharge(folder, ["NANCON"], period).records
    assert rec.values.tolist() == [3.0] * 10  # one value per day of the run
    assert (
        str(rec.stamps[0]) == "2000-01-01T00:00:00" and str(rec.stamps[-1]) == "2000-01-10T00:00:00"
    )
    (alone,) = read_recharge(folder, ["NANCON"]).records
    assert alone.values.tolist() == [3.0]  # without a window the row stays alone


def test_the_chronicle_that_covers_the_run_is_read(scratch):
    daily = "recharge_custom_NANCON_20000101_20021231_D.csv"
    old = "recharge_custom_NANCON_19900101_20241231_D.csv"
    folder = folder_of(scratch, ("NANCON",), {name: "2000-01-01,1.0\n" for name in (old, daily)})
    (rec,) = read_recharge(
        folder, ["NANCON"], (datetime(2000, 1, 1), datetime(2002, 12, 31))
    ).records
    assert rec.path.name == daily
    (rec,) = read_recharge(
        folder, ["NANCON"], (datetime(1995, 1, 1), datetime(2002, 12, 31))
    ).records
    assert rec.path.name == old  # only the old one covers 1995


def test_a_longer_station_id_keeps_its_own_chronicle(scratch):
    folder = folder_of(
        scratch,
        ("NANCON", "NANCON_REA"),
        {
            "recharge_custom_NANCON_20000101_20021231_D.csv": "2000-01-01,1.0\n",
            "recharge_custom_NANCON_REA_19900101_20201231_D.csv": "1990-01-01,2.0\n",
        },
    )
    (rec,) = read_recharge(folder, ["NANCON"]).records
    assert rec.path.name == "recharge_custom_NANCON_20000101_20021231_D.csv"
    (rec,) = read_recharge(folder, ["NANCON_REA"]).records
    assert rec.path.name == "recharge_custom_NANCON_REA_19900101_20201231_D.csv"


def test_an_aware_stamp_is_converted_to_utc_then_made_naive(scratch):
    # 12:00 at +02:00 is 10:00 UTC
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


def test_flow_codes_are_clamped_to_integers_one_to_five(scratch):
    folder = folder_of(
        scratch,
        ("S1",),
        {
            "flow_state_custom_S1_20200101_20200104_D.csv": "2020-01-01,0\n2020-01-02,1\n2020-01-03,3\n2020-01-04,7\n"
        },
        unit="code",
        variable="flow_state",
    )
    spec = stations.StationFile(source="file", path=folder, stations=["S1"])
    request = Request("flow_state", folder, start=datetime(2020, 1, 1), end=datetime(2020, 1, 31))
    loaded = stations.SOURCES["flow_state_file"](spec, request, Call.local("."))
    (rec,) = loaded.records
    assert rec.values.tolist() == [1.0, 1.0, 3.0, 5.0]  # clamped to [1, 5], never expanded
    assert (rec.unit, rec.variable) == ("code", "flow_state")


def test_a_column_name_of_the_spec_replaces_the_default(scratch):
    folder = folder_of(scratch, ("S1",), {})
    (folder / "recharge_custom_S1.csv").write_text("timestamp,flow\n2020-01-01,4.0\n")
    spec = stations.StationFile(
        source="file", path=folder, date_column="timestamp", value_column="flow"
    )
    (rec,) = chronicles.read_chronicles(
        spec, Request("recharge", folder), Call.local("."), variable="recharge", unit="mm/day"
    ).records
    assert rec.values.tolist() == [4.0]


def test_the_unit_of_the_location_file_wins_over_the_written_unit(scratch):
    loc = scratch / "loc"
    loc.mkdir()
    (loc / "recharge_custom_LOC.csv").write_text("id,x,y,crs,unit\nA,1,2,EPSG:2154,m\n")
    (loc / "recharge_custom_A.csv").write_text("datetime,value\n2000-01-01,2.0\n")
    spec = stations.StationFile(source="file", path=loc, unit="mm/day")
    with pytest.raises(DataError) as raised:
        chronicles.read_chronicles(
            spec, Request("recharge", loc), Call.local("."), variable="recharge", unit="mm/day"
        )
    assert raised.value.code == "E201"  # m and mm/day disagree, the file wins and refuses


# -- the registries --------------------------------------------------------------------------------


def test_the_sources_and_sections_of_the_module():
    assert sorted(stations.SOURCES) == [
        "discharge_file",
        "discharge_hubeau",
        "flow_state_file",
        "flow_state_hubeau",
        "groundwater_level_file",
        "groundwater_level_hubeau",
        "water_quality_file",
        "water_quality_hubeau",
    ]
    assert sorted(stations.SECTIONS) == [
        "discharge",
        "flow_state",
        "groundwater_level",
        "water_quality",
    ]


def test_a_section_picks_the_options_class_of_each_source_by_its_name():
    section = stations.SECTIONS["discharge"].model_validate(
        {
            "start": "2015-01-01",
            "end": "2020-12-31",
            "sources": [
                {"source": "hubeau", "stations": ["J001401001"], "product": "QixM"},
                {"source": "file", "path": "data/discharge"},
            ],
        }
    )
    hubeau, file = section.sources
    assert isinstance(hubeau, stations.DischargeHubeau) and hubeau.product == "QIXM"
    assert isinstance(file, stations.StationFile) and file.crs is None


@pytest.mark.parametrize(
    ("written", "read"),
    [("20000101", "2000-01-01T00:00:00"), ("946684800000", "2000-01-01T00:00:00")],
)
def test_a_date_written_as_a_number_is_read(scratch, written, read):
    folder = folder_of(scratch, ("S1",), {"recharge_custom_S1.csv": f"{written},1.0\n"})
    (rec,) = read_recharge(folder, ["S1"]).records
    assert str(rec.stamps[0]) == read


@pytest.mark.parametrize("written", ["946684800", "2000", "36526", "20001350"])
def test_a_number_that_is_no_date_is_refused(scratch, written):
    folder = folder_of(scratch, ("S1",), {"recharge_custom_S1.csv": f"{written},1.0\n"})
    with pytest.raises(DataError, match="Write the dates as") as info:
        read_recharge(folder, ["S1"])
    assert info.value.code == "E201"


@pytest.mark.parametrize(
    ("product", "served"), [("depth", "niveau_nappe_eau"), ("level", "profondeur_nappe")]
)
def test_a_piezometer_never_reads_a_level_as_a_depth(wire, online, product, served):
    root, call = online
    wire.route("/chroniques", {"data": [{"date_mesure": "2020-01-01", served: 87.3}]})
    wire.route("/stations", {"data": [{"code_bss": "BSS1"}]})
    spec = stations.GroundwaterLevelHubeau(source="hubeau", stations=["BSS1"], product=product)
    request = request_of(root, "groundwater_level")
    with pytest.raises(DataError, match="every named station"):
        stations.SOURCES["groundwater_level_hubeau"](spec, request, call)


@pytest.mark.parametrize(("required", "kept"), [(True, 0), (False, 1)])
def test_a_frozen_onde_station_is_dropped_only_when_observations_are_required(
    wire, online, required, kept
):
    root, call = online
    wire.route(
        "/observations",
        {"data": [{"date_observation": "2020-01-05", "code_ecoulement": "1"}], "next": None},
    )
    wire.route("/stations", {"data": [{"code_station": "F1", "etat_station": "Gel\u00e9e"}]})
    spec = stations.FlowStateHubeau(source="hubeau", require_observations=required)
    request = request_of(root, "flow_state", bbox=BOX)
    loaded = stations.SOURCES["flow_state_hubeau"](spec, request, call)
    assert len(loaded.records) == kept
