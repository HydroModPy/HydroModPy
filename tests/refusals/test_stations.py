"""Refusals of the station series: one input per row with its class, code and sentence.

The file refusals read a scratch folder. The Hub'Eau ones go through a fake wire or are refused
before any request. No test opens the network.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pytest
from pydantic import ValidationError
from shapely.geometry import box

from hydromodpy.call import Call
from hydromodpy.data import lock, stations
from hydromodpy.data.source import Request
from hydromodpy.errors import ConfigError, DataError, NotFoundError

EXAMPLES = Path("/home/bb/.cache/hmp-frozen/74654eb1d/examples/data")
START, END = datetime(2020, 1, 1), datetime(2020, 1, 31)
BOX = (385087.5, 6814387.5, 396862.5, 6827287.5)


def folder_of(scratch: Path, files: dict[str, str], loc: str | None = None, name="hydrometry"):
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


def read(folder: Path, *, ids=None, period=None, request=None, source="hydrometry_file", **keys):
    spec = stations.StationFile(source="file", path=folder, station_ids=ids, **keys)
    variable = source.removesuffix("_file")
    request = request or Request(
        variable, folder, start=period and period[0], end=period and period[1]
    )
    return stations.SOURCES[source](spec, request, Call.local("."))


CHRONICLE = "datetime,value\n2020-01-01,1.0\n2020-01-02,2.0\n"
FILES = {"hydrometry_custom_S1.csv": CHRONICLE, "hydrometry_custom_S2.csv": CHRONICLE}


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
    return lambda: read(folder / "hydrometry_custom_S1.csv")


def case_chronicle_of_another_station(scratch):
    name = "hydrometry_custom_S2_20200101_20200102_D.csv"
    folder = folder_of(scratch, {**FILES, name: CHRONICLE})
    return lambda: read(folder / name, ids=["S1"])


def case_two_chronicles(scratch):
    files = {**FILES, "hydrometry_custom_S1_20200101_20200102_D.csv": CHRONICLE}
    return lambda: read(folder_of(scratch, files), ids=["S1"])


def case_no_chronicle_covers(scratch):
    files = {
        "hydrometry_custom_S1_20000101_20001231_D.csv": CHRONICLE,
        "hydrometry_custom_S1_20010101_20011231_D.csv": CHRONICLE,
    }
    return lambda: read(folder_of(scratch, files), ids=["S1"], period=(START, END))


def case_no_unit(scratch):
    folder = folder_of(scratch, FILES, loc="id,x,y,crs\nS1,1,2,EPSG:2154\n")
    return lambda: read(folder, ids=["S1"])


def case_unit_disagrees(scratch):
    return lambda: read(folder_of(scratch, FILES), ids=["S1"], source_unit="L/s")


def case_no_value_column(scratch):
    folder = folder_of(scratch, {"hydrometry_custom_S1.csv": "datetime,flow\n2020-01-01,1.0\n"})
    return lambda: read(folder, ids=["S1"])


def case_no_id_column(scratch):
    folder = folder_of(scratch, FILES, loc="name,x,y\nS1,1,2\n")
    return lambda: read(folder, ids=["S1"])


def case_every_station_outside_the_mask(scratch):
    folder = folder_of(scratch, FILES)
    request = Request("hydrometry", folder, crs="EPSG:2154", mask=box(0, 0, 10, 10))
    return lambda: read(folder, request=request)


def case_unknown_mask_format(scratch):
    folder = folder_of(scratch, FILES)
    (scratch / "mask.txt").write_text("x")
    return lambda: read(folder, ids=["S1"], mask_path=scratch / "mask.txt")


FILE_ROWS = [
    (
        case_absent_station,
        DataError,
        "E204",
        r"station_ids declares \['NOPE'\], absent from hydrometry_custom_LOC.csv",
    ),
    (
        case_no_location_file,
        NotFoundError,
        "E211",
        r"no hydrometry_file_LOC\.\* .* Add the location file",
    ),
    (case_no_path, NotFoundError, "E211", r"hydrometry: data path not found: .*nowhere\. Fix path"),
    (case_not_a_csv, DataError, "E204", r"series\.txt is no chronicle"),
    (
        case_chronicle_of_several_stations,
        DataError,
        "E204",
        r"is the chronicle of one station, and the source reads 2 \(S1, S2\)",
    ),
    (
        case_chronicle_of_another_station,
        DataError,
        "E204",
        r"is named for station S2, and the source reads station S1",
    ),
    (
        case_two_chronicles,
        DataError,
        "E204",
        r"station S1 has 2 chronicles in .*Nothing tells which one to read",
    ),
    (
        case_no_chronicle_covers,
        DataError,
        "E204",
        r"None covers the run from 2020-01-01 to 2020-01-31",
    ),
    (case_no_unit, DataError, "E201", r"station 'S1' has no unit\. Add a 'unit' column"),
    (
        case_unit_disagrees,
        DataError,
        "E201",
        r"unit 'm3/s' in its location file and source_unit = 'L/s'",
    ),
    (case_no_value_column, DataError, "E201", r"has no value column 'value'.*Set col_value"),
    (
        case_no_id_column,
        DataError,
        "E201",
        r"misses one of the columns \['id', 'x', 'y'\].*Set col_id",
    ),
    (
        case_every_station_outside_the_mask,
        DataError,
        "E204",
        r"every station of source 'file' lies outside the mask the watershed",
    ),
    (case_unknown_mask_format, DataError, "E201", r"unsupported mask format '\.txt'"),
]


@pytest.mark.parametrize(
    ("case", "error", "code", "message"), FILE_ROWS, ids=[row[0].__name__ for row in FILE_ROWS]
)
def test_a_file_refusal(scratch, case, error, code, message):
    with pytest.raises(error, match=message) as raised:
        case(scratch)()
    assert type(raised.value) is error and raised.value.code == code
    assert "\n" not in str(raised.value)


# -- the options ------------------------------------------------------------------------------------


OPTION_ROWS = [
    (
        stations.HydrometryHubeau,
        {"source": "hubeau", "product": "HmnJ"},
        "not supported. Use one of 'HIXM'",
    ),
    (stations.HydrometryHubeau, {"source": "hubeau", "max_stations": 0}, "greater than 0"),
    (
        stations.HydrometryHubeau,
        {"source": "hubeau", "fallback_search_radius_km": 0},
        "greater than 0",
    ),
    (
        stations.HydrometryHubeau,
        {"source": "hubeau", "sensor": 1},
        "Extra inputs are not permitted",
    ),
    (stations.PiezometryHubeau, {"source": "hubeau"}, "product"),
    (stations.PiezometryHubeau, {"source": "hubeau", "product": "head"}, "'level' or 'depth'"),
    (stations.StationFile, {"source": "file"}, "path"),
    (stations.StationFile, {"source": "file", "path": "x", "product": "QmnJ"}, "Extra inputs"),
    (stations.HydrometryHubeau, {"source": "hubeau", "path": "x"}, "Extra inputs"),
    (stations.StationFile, {"source": "hubeau", "path": "x"}, "'file'"),
    (
        stations.WaterQualityHubeau,
        {"source": "hubeau", "site_type": "lake"},
        "'river' or 'piezometer'",
    ),
]


@pytest.mark.parametrize(("cls", "keys", "message"), OPTION_ROWS)
def test_an_option_refusal(cls, keys, message):
    with pytest.raises(ValidationError, match=message):
        cls(**keys)


def test_a_section_entry_names_its_source():
    with pytest.raises(ValidationError, match="Unable to extract tag using discriminator 'source'"):
        stations.HydrometryData(sources=[{"station_ids": ["J001401001"]}])
    with pytest.raises(ValidationError, match="'custom' found using 'source'"):
        stations.HydrometryData(sources=[{"source": "custom", "path": "x"}])


def test_a_section_needs_a_source_and_both_dates_or_none():
    with pytest.raises(ValidationError, match="at least 1 item"):
        stations.HydrometryData(sources=[])
    with pytest.raises(ValidationError, match="date_end is missing"):
        stations.HydrometryData(
            date_start="2020-01-01", sources=[{"source": "file", "path": "data/hydrometry"}]
        )


# -- Hub'Eau ---------------------------------------------------------------------------------------------


def request_of(root: Path, **keys) -> Request:
    keys = {"start": START, "end": END, **keys}
    return Request("hydrometry", root / "hydrometry", crs="EPSG:2154", **keys)


def online(scratch: Path) -> Call:
    return Call.bounded(scratch, hosts=("hubeau.eaufrance.fr",), data_root=scratch / "data")


class Reply:
    def __init__(self, payload):
        self.status_code, self.payload, self.headers = 200, payload, {}

    def json(self):
        return self.payload

    def close(self):
        pass


@pytest.fixture
def empty_wire(monkeypatch):
    """The referential knows the stations and the observation service has nothing."""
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


def test_every_named_station_without_data_is_refused(scratch, empty_wire):
    spec = stations.HydrometryHubeau(
        source="hubeau", station_ids=["J000000001", "J000000002"], product="QmnJ"
    )
    call = online(scratch)
    with pytest.raises(
        DataError, match=r"every named station of source 'hubeau' was dropped"
    ) as raised:
        stations.SOURCES["hydrometry_hubeau"](spec, request_of(scratch / "data"), call)
    assert raised.value.code == "E204"
    assert "returned no QmnJ observation between 2020-01-01 and 2020-01-31" in str(raised.value)
    assert "['J000000001', 'J000000002']" in str(raised.value)


def test_a_search_that_finds_no_data_only_warns(scratch, empty_wire):
    spec = stations.HydrometryHubeau(source="hubeau", product="QmnJ")
    request = request_of(scratch / "data", bbox=BOX)
    with pytest.warns(
        UserWarning, match="No station of the search lies inside: the variable is empty"
    ):
        loaded = stations.SOURCES["hydrometry_hubeau"](spec, request, online(scratch))
    assert loaded.records == () and loaded.dropped == (
        "J000000001: returned no QmnJ observation between 2020-01-01 and 2020-01-31",
    )


def hub_call(scratch: Path) -> tuple[Callable, Call]:
    return stations.SOURCES["hydrometry_hubeau"], online(scratch)


REQUEST_ROWS = [
    (
        {"spec": {"station_ids": ["A"]}, "request": {"start": None, "end": None}},
        DataError,
        "E207",
        r"source 'hubeau' needs a period",
    ),
    (
        {"spec": {}, "request": {}},
        DataError,
        "E207",
        r"selects nothing: it carries neither an extent nor a station id",
    ),
    (
        {"spec": {"station_ids": ["A"]}, "request": {"bbox": BOX}},
        DataError,
        "E208",
        r"carries \['extent', 'station_ids'\] at once",
    ),
]


@pytest.mark.parametrize(("keys", "error", "code", "message"), REQUEST_ROWS)
def test_a_malformed_hub_eau_request_is_refused_before_any_request(
    scratch, keys, error, code, message
):
    fn, call = hub_call(scratch)
    spec = stations.HydrometryHubeau(source="hubeau", **keys["spec"])
    with pytest.raises(error, match=message) as raised:
        fn(spec, request_of(scratch / "data", **keys["request"]), call)
    assert raised.value.code == code


def test_a_cache_miss_with_no_allowed_host_is_refused(scratch):
    spec = stations.HydrometryHubeau(source="hubeau", station_ids=["J000000001"], product="QmnJ")
    call = Call.bounded(scratch, hosts=(), data_root=scratch / "data")
    with pytest.raises(ConfigError, match="hubeau.eaufrance.fr") as raised:
        stations.SOURCES["hydrometry_hubeau"](spec, request_of(scratch / "data"), call)
    assert raised.value.code == "E107"


@pytest.mark.skipif(not (EXAMPLES / "hydrometry").is_dir(), reason="the v2 examples are not here")
def test_a_frozen_run_replays_the_cache_and_refuses_the_download_of_water_quality(scratch):
    root = scratch / "data"
    (root / "hydrometry").mkdir(parents=True)
    for path in (EXAMPLES / "hydrometry").glob("hydrometry_hubeau_J001401001*"):
        shutil.copy(path, root / "hydrometry" / path.name)
    pin = lock.lock_project(lock.lockfile_path(scratch / "project"), root)
    frozen = Call.bounded(scratch, hosts=(), data_root=root)
    frozen = Call(**{**frozen.__dict__, "lock": pin})
    spec = stations.HydrometryHubeau(source="hubeau", station_ids=["J001401001"], product="QmnJ")
    request = Request(
        "hydrometry", root / "hydrometry", start=datetime(2015, 1, 1), end=datetime(2020, 12, 31)
    )
    (rec,) = stations.SOURCES["hydrometry_hubeau"](spec, request, frozen).records
    assert rec.values.sum() == 1453.987
    quality = stations.WaterQualityHubeau(source="hubeau", station_ids=["W1"])
    asked = Request("water_quality", root / "water_quality", start=START, end=END)
    with pytest.raises(DataError, match=r"forbids a download: water_quality/hubeau/-") as raised:
        stations.SOURCES["water_quality_hubeau"](
            quality, asked, Call(**{**frozen.__dict__, "bounds": online(scratch).bounds})
        )
    assert raised.value.code == "E210"
