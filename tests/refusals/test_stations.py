"""Refusals of the station series: one input per row with its error class and code.

The file refusals read a scratch folder, the Hub'Eau ones go through a fake wire or are
refused before any request. No test opens the network.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from pydantic import ValidationError
from shapely.geometry import box

from hydromodpy.call import Call
from hydromodpy.data import stations
from hydromodpy.data.source import Request
from hydromodpy.errors import ConfigError, DataError, NotFoundError

START, END = datetime(2020, 1, 1), datetime(2020, 1, 31)
BOX = (385087.5, 6814387.5, 396862.5, 6827287.5)


def folder_of(scratch: Path, files: dict[str, str], loc: str | None = None, name="discharge"):
    folder = scratch / name
    folder.mkdir()
    default = (
        "id,x,y,crs,unit\nS1,389000,6816000,EPSG:2154,m3/s\nS2,100000,6700000,EPSG:2154,m3/s\n"
    )
    if loc != "":
        (folder / f"{name}_custom_LOC.csv").write_text(default if loc is None else loc)
    for file, text in files.items():
        (folder / file).write_text(text)
    return folder


def read(folder: Path, *, ids=None, period=None, request=None, source="discharge_file", **keys):
    spec = stations.StationFile(source="file", path=folder, stations=ids, **keys)
    variable = source.removesuffix("_file")
    request = request or Request(
        variable, folder, start=period and period[0], end=period and period[1]
    )
    return stations.SOURCES[source](spec, request, Call.local("."))


CHRONICLE = "datetime,value\n2020-01-01,1.0\n2020-01-02,2.0\n"
FILES = {"discharge_custom_S1.csv": CHRONICLE, "discharge_custom_S2.csv": CHRONICLE}


def case_absent_station(scratch):
    return lambda: read(folder_of(scratch, FILES), ids=["NOPE"])


def case_no_location_file(scratch):
    return lambda: read(folder_of(scratch, FILES, loc=""), ids=["S1"])


def case_no_path(scratch):
    return lambda: read(scratch / "nowhere")


def case_not_a_csv(scratch):
    folder = folder_of(scratch, FILES)
    (folder / "series.txt").write_text(CHRONICLE)
    return lambda: read(folder / "series.txt", ids=["S1"])


def case_chronicle_of_several_stations(scratch):
    folder = folder_of(scratch, FILES)
    return lambda: read(folder / "discharge_custom_S1.csv")


def case_chronicle_of_another_station(scratch):
    name = "discharge_custom_S2_20200101_20200102_D.csv"
    folder = folder_of(scratch, {**FILES, name: CHRONICLE})
    return lambda: read(folder / name, ids=["S1"])


def case_two_chronicles(scratch):
    files = {**FILES, "discharge_custom_S1_20200101_20200102_D.csv": CHRONICLE}
    return lambda: read(folder_of(scratch, files), ids=["S1"])


def case_no_chronicle_covers(scratch):
    files = {
        "discharge_custom_S1_20000101_20001231_D.csv": CHRONICLE,
        "discharge_custom_S1_20010101_20011231_D.csv": CHRONICLE,
    }
    return lambda: read(folder_of(scratch, files), ids=["S1"], period=(START, END))


def case_no_unit(scratch):
    folder = folder_of(scratch, FILES, loc="id,x,y,crs\nS1,1,2,EPSG:2154\n")
    return lambda: read(folder, ids=["S1"])


def case_unit_disagrees(scratch):
    return lambda: read(folder_of(scratch, FILES), ids=["S1"], unit="L/s")


def case_no_value_column(scratch):
    folder = folder_of(scratch, {"discharge_custom_S1.csv": "datetime,flow\n2020-01-01,1.0\n"})
    return lambda: read(folder, ids=["S1"])


def case_no_id_column(scratch):
    folder = folder_of(scratch, FILES, loc="name,x,y\nS1,1,2\n")
    return lambda: read(folder, ids=["S1"])


def case_metres_read_as_degrees(scratch):
    folder = folder_of(scratch, FILES, loc="id,x,y,unit\nS1,389000,6816000,m3/s\n")
    return lambda: read(folder, ids=["S1"])


def case_unknown_crs(scratch):
    folder = folder_of(scratch, FILES, loc="id,x,y,crs,unit\nS1,389000,6816000,Lambert,m3/s\n")
    return lambda: read(folder, ids=["S1"])


def case_every_station_outside_the_mask(scratch):
    folder = folder_of(scratch, FILES)
    request = Request("discharge", folder, crs="EPSG:2154", mask=box(0, 0, 10, 10))
    return lambda: read(folder, request=request)


def case_unknown_mask_format(scratch):
    folder = folder_of(scratch, FILES)
    (scratch / "mask.txt").write_text("x")
    return lambda: read(folder, ids=["S1"], mask=scratch / "mask.txt")


FILE_ROWS = [
    (case_absent_station, DataError, "E204"),
    (case_no_location_file, NotFoundError, "E211"),
    (case_no_path, NotFoundError, "E211"),
    (case_not_a_csv, DataError, "E204"),
    (case_chronicle_of_several_stations, DataError, "E204"),
    (case_chronicle_of_another_station, DataError, "E204"),
    (case_two_chronicles, DataError, "E204"),
    (case_no_chronicle_covers, DataError, "E204"),
    (case_no_unit, DataError, "E201"),
    (case_unit_disagrees, DataError, "E201"),
    (case_no_value_column, DataError, "E201"),
    (case_no_id_column, DataError, "E201"),
    (case_metres_read_as_degrees, DataError, "E201"),
    (case_unknown_crs, DataError, "E201"),
    (case_every_station_outside_the_mask, DataError, "E204"),
    (case_unknown_mask_format, DataError, "E201"),
]


@pytest.mark.parametrize(
    ("case", "error", "code"), FILE_ROWS, ids=[row[0].__name__ for row in FILE_ROWS]
)
def test_a_file_refusal(scratch, case, error, code):
    with pytest.raises(error) as raised:
        case(scratch)()
    assert type(raised.value) is error and raised.value.code == code
    assert "\n" not in str(raised.value)  # one line


# -- the options ------------------------------------------------------------------------------------


OPTION_ROWS = [
    (stations.DischargeHubeau, {"source": "hubeau", "product": "HmnJ"}),
    (stations.DischargeHubeau, {"source": "hubeau", "max_stations": 0}),
    (stations.DischargeHubeau, {"source": "hubeau", "search_radius": "0 km"}),
    (stations.DischargeHubeau, {"source": "hubeau", "sensor": 1}),
    (stations.GroundwaterLevelHubeau, {"source": "hubeau"}),
    (stations.GroundwaterLevelHubeau, {"source": "hubeau", "product": "head"}),
    (stations.StationFile, {"source": "file"}),
    (stations.StationFile, {"source": "file", "path": "x", "product": "QmnJ"}),
    (stations.DischargeHubeau, {"source": "hubeau", "path": "x"}),
    (stations.StationFile, {"source": "hubeau", "path": "x"}),
    (stations.WaterQualityHubeau, {"source": "hubeau", "site_type": "lake"}),
]


@pytest.mark.parametrize(("cls", "keys"), OPTION_ROWS)
def test_an_option_refusal(cls, keys):
    with pytest.raises(ValidationError):
        cls(**keys)


def test_a_section_entry_names_its_source():
    with pytest.raises(ValidationError):
        stations.DischargeData(sources=[{"stations": ["J001401001"]}])
    with pytest.raises(ValidationError):
        stations.DischargeData(sources=[{"source": "custom", "path": "x"}])


def test_a_section_needs_a_source_and_ordered_dates():
    with pytest.raises(ValidationError):
        stations.DischargeData(sources=[])
    with pytest.raises(ValidationError):
        stations.DischargeData(
            start="2021-01-01",
            end="2020-01-01",
            sources=[{"source": "file", "path": "data/discharge"}],
        )


# -- Hub'Eau, refused before any request --------------------------------------------------------------


def request_of(root: Path, **keys) -> Request:
    keys = {"start": START, "end": END, **keys}
    return Request("discharge", root / "discharge", crs="EPSG:2154", **keys)


def online(scratch: Path) -> Call:
    return Call.bounded(scratch, hosts=("hubeau.eaufrance.fr",), data_root=scratch / "data")


REQUEST_ROWS = [
    ({"spec": {"stations": ["A"]}, "request": {"start": None, "end": None}}, DataError, "E207"),
    ({"spec": {}, "request": {}}, DataError, "E207"),
    ({"spec": {"stations": ["A"]}, "request": {"bbox": BOX}}, DataError, "E208"),
]


@pytest.mark.parametrize(("keys", "error", "code"), REQUEST_ROWS)
def test_a_malformed_hub_eau_request_is_refused_before_any_request(scratch, keys, error, code):
    spec = stations.DischargeHubeau(source="hubeau", **keys["spec"])
    with pytest.raises(error) as raised:
        stations.SOURCES["discharge_hubeau"](
            spec, request_of(scratch / "data", **keys["request"]), online(scratch)
        )
    assert raised.value.code == code


def test_a_cache_miss_with_no_allowed_host_is_refused(scratch):
    spec = stations.DischargeHubeau(source="hubeau", stations=["J000000001"], product="QmnJ")
    call = Call.bounded(scratch, hosts=(), data_root=scratch / "data")
    with pytest.raises(ConfigError) as raised:
        stations.SOURCES["discharge_hubeau"](spec, request_of(scratch / "data"), call)
    assert raised.value.code == "E107" and "hubeau.eaufrance.fr" in str(raised.value)


@pytest.fixture
def empty_wire(monkeypatch):
    """The referential knows one station and the observation service has nothing."""
    import requests

    from hydromodpy.data import http

    def request(self, method, url, **kw):
        if url.endswith("/referentiel/stations"):
            return Reply(
                {
                    "data": [
                        {
                            "code_station": "J000000001",
                            "longitude_station": -1,
                            "latitude_station": 48,
                        }
                    ]
                }
            )
        return Reply({"data": []})

    monkeypatch.setattr(requests.Session, "request", request)
    monkeypatch.setattr(
        http.socket, "getaddrinfo", lambda h, p: [(2, 1, 6, "", ("93.184.216.34", 0))]
    )


class Reply:
    def __init__(self, payload):
        self.status_code, self.payload, self.headers = 200, payload, {}

    def json(self):
        return self.payload

    def close(self):
        pass


def test_every_named_station_without_data_is_refused(scratch, empty_wire):
    spec = stations.DischargeHubeau(
        source="hubeau", stations=["J000000001", "J000000002"], product="QmnJ"
    )
    with pytest.raises(DataError) as raised:
        stations.SOURCES["discharge_hubeau"](spec, request_of(scratch / "data"), online(scratch))
    assert raised.value.code == "E204" and "every named station" in str(raised.value)


def test_a_search_that_finds_no_data_only_warns(scratch, empty_wire):
    spec = stations.DischargeHubeau(source="hubeau", product="QmnJ")
    request = request_of(scratch / "data", bbox=BOX)
    with pytest.warns(UserWarning, match="the variable is empty"):
        loaded = stations.SOURCES["discharge_hubeau"](spec, request, online(scratch))
    assert loaded.records == () and len(loaded.dropped) == 1


@pytest.fixture
def outside_wire(monkeypatch):
    """The referential knows one station with data, and it lies outside the mask."""
    import requests

    from hydromodpy.data import http

    def request(self, method, url, **kw):
        if url.endswith("/referentiel/stations"):
            return Reply(
                {
                    "data": [
                        {
                            "code_station": "J000000001",
                            "longitude_station": -1,
                            "latitude_station": 48,
                        }
                    ]
                }
            )
        return Reply({"data": [{"date_obs_elab": "2020-01-01", "resultat_obs_elab": 1000}]})

    monkeypatch.setattr(requests.Session, "request", request)
    monkeypatch.setattr(
        http.socket, "getaddrinfo", lambda h, p: [(2, 1, 6, "", ("93.184.216.34", 0))]
    )


def test_a_search_whose_stations_all_lie_outside_the_mask_only_warns(scratch, outside_wire):
    spec = stations.DischargeHubeau(source="hubeau", product="QmnJ")
    request = request_of(scratch / "data", bbox=BOX, mask=box(0, 0, 10, 10))
    with pytest.warns(UserWarning, match="the variable is empty"):
        loaded = stations.SOURCES["discharge_hubeau"](spec, request, online(scratch))
    assert loaded.records == () and len(loaded.dropped) == 1
