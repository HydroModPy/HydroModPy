"""The series a user brings: how their tables are written, and where their stations are said."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from hydromodpy.call import Call
from hydromodpy.data.chronicles import read_chronicles
from hydromodpy.data.source import FileOptions, Request
from hydromodpy.errors import DataError, HmpError

F4 = {"id": "F4", "x": 363780.7, "y": 6897112.7, "crs": "EPSG:2154", "unit": "m"}
P5 = {"id": "P5", "x": 363900.0, "y": 6897200.0, "crs": "EPSG:2154", "unit": "cm"}
ISO = "datetime,value\n2016-02-03,2.5\n2016-02-14,2.6\n"
DAYS = ["2016-02-03", "2016-02-14"]


def read(folder, path=".", **keys):
    keys.setdefault("locations", F4)
    spec = FileOptions(path=folder / path, **keys)
    request = Request("groundwater_level", folder)
    return read_chronicles(
        spec, request, Call.local(folder), variable="groundwater_level", unit="m"
    )


def series(record):
    return [str(s)[:10] for s in record.stamps], record.values.tolist()


@pytest.mark.parametrize(
    ("content", "keys"),
    [
        pytest.param(ISO, {}, id="iso"),
        pytest.param("datetime;value\n03/02/2016;2,5\n14/02/2016;2,6\n", {}, id="french_excel"),
        pytest.param("datetime\tvalue\n02/03/2016\t2.5\n02/14/2016\t2.6\n", {}, id="month_first"),
        pytest.param('datetime,value\n2016-02-03,"2,5"\n2016-02-14,"2,6"\n', {}, id="quoted"),
        pytest.param("# logger 12\n\n" + ISO, {}, id="comment_then_blank_is_skipped"),
        pytest.param(ISO.replace("\n", ",é\n"), {}, id="cp1252"),
        pytest.param(ISO + ",\n,\n", {}, id="empty_rows"),
        pytest.param(
            "datetime,value\n03/02/2016,2.5\n14/02/2016,2.6\n",
            {"date_format": "%d/%m/%Y"},
            id="date_format",
        ),
        pytest.param(
            "datetime,value\n03022016,2.5\n14022016,2.6\n", {"date_format": "%d%m%Y"}, id="zeros"
        ),
        pytest.param(
            "jour,niveau\n20160203,2.5\n20160214,2.6\n",
            {"date_column": "jour", "value_column": "niveau"},
            id="own_columns",
        ),
    ],
)
def test_a_csv_is_read_as_it_is_usually_written(scratch, content, keys):
    (scratch / "F4.csv").write_bytes(content.encode("cp1252"))
    (record,) = read(scratch, **keys).records
    assert series(record) == (DAYS, [2.5, 2.6])


def test_three_decimals_after_a_comma_are_decimals_beside_a_semicolon(scratch):
    (scratch / "F4.csv").write_text("datetime;value\n2016-02-03;2,345\n2016-02-14;-0,125\n")
    assert read(scratch).records[0].values.tolist() == [2.345, -0.125]


@pytest.mark.parametrize("code", [-9999, "ND"])
def test_a_missing_value_is_a_hole(scratch, code):
    (scratch / "F4.csv").write_text(ISO + f"2016-02-15,{code}\n2016-02-16,\n")
    values = read(scratch, nodata=code).records[0].values
    np.testing.assert_array_equal(values, [2.5, 2.6, np.nan, np.nan])


@pytest.mark.parametrize(
    ("content", "said"),
    [
        ("datetime,value\n01/02/2016,2.5\n01/03/2016,2.6\n", "line 2.*date_format"),
        ("datetime,value\n13/02/2016,2.5\n02/14/2016,2.6\n", "line 3.*no date"),
        ("datetime,value\n01/02/16,2.5\n", "two digits"),
        ("datetime,value\n2016-02-03,2.5\nhier,2.6\n", "line 3.*no date"),
        ("datetime,value\n2016-02-03,2.5\n,2.6\n", "line 3.*no date"),
        ("datetime,value\n2016-02-03,<0.5\n", "line 2.*no number"),
        ('datetime,value\n2016-02-03,"1,234"\n', "Set decimal"),
        ("datetime,value\n2016-02-03,2.5\n2016-02-04,-9999\n", "line 3.*nodata"),
        ("id,datetime,value\nF4,2016-02-03,2.5\nP5,2016-02-04,3\n", "station_column = 'id'"),
        ("bss,datetime,value\nA,2016-02-03,2.5\nB,2016-02-03,3\n", "station_column = 'bss'"),
        ("", "is empty"),
        ("a;b\n1;2\n", "Set date_column"),
    ],
)
def test_a_table_that_reads_two_ways_or_not_at_all_is_refused(scratch, content, said):
    (scratch / "F4.csv").write_text(content)
    with pytest.raises(DataError, match=said) as refusal:
        read(scratch)
    assert refusal.value.code.endswith("E201")


def test_each_station_of_the_project_reads_its_own_file(scratch):
    (scratch / "F4.csv").write_text(ISO)
    (scratch / "forage 5.csv").write_text(ISO.replace("2.", "25"))
    loaded = read(scratch, locations=[F4, {**P5, "file": "forage 5.csv"}])
    assert {r.station_id: r.values.tolist() for r in loaded.records} == {
        "F4": [2.5, 2.6],
        "P5": pytest.approx([2.55, 2.56]),
    }
    assert [(r.x, r.crs) for r in loaded.records] == [
        (F4["x"], "EPSG:2154"),
        (P5["x"], "EPSG:2154"),
    ]
    assert {p.name for p in loaded.files} == {"F4.csv", "forage 5.csv"}


def test_a_file_column_of_the_location_file_names_the_chronicle(scratch):
    (scratch / "puits_LOC.csv").write_text(
        "id;x;y;crs;unit;file\n001;363780,7;6897112,7;EPSG:2154;m;nord.csv\n"
    )
    (scratch / "nord.csv").write_text(ISO)
    (record,) = read(scratch, locations=None).records
    assert (record.station_id, record.x, record.values.tolist()) == ("001", 363780.7, [2.5, 2.6])


def test_the_name_with_the_kind_of_data_comes_before_the_plain_one(scratch):
    (scratch / "F4.csv").write_text(ISO.replace("2.", "9."))
    (scratch / "groundwater_level_file_F4_D.csv").write_text(ISO)
    assert read(scratch).records[0].values.tolist() == [2.5, 2.6]


@pytest.mark.parametrize("suffix", [".csv", ".parquet"])
def test_one_table_holds_several_stations(scratch, suffix):
    table = pd.DataFrame(
        {"bss": ["F4", "P5"] * 2, "datetime": np.repeat(DAYS, 2), "value": [2.5, 250, 2.6, 260]}
    )
    path = scratch / f"all{suffix}"
    table.to_csv(path, index=False) if suffix == ".csv" else table.to_parquet(path)
    loaded = read(scratch, path.name, locations=[F4, P5], station_column="bss")
    assert [series(r) for r in loaded.records] == [(DAYS, [2.5, 2.6])] * 2
    assert loaded.files == (path,)


def test_a_parquet_series_keeps_its_dates_in_the_index(scratch):
    index = pd.DatetimeIndex(DAYS, name="datetime")
    pd.DataFrame({"value": [2.5, 2.6]}, index=index).to_parquet(scratch / "F4.parquet")
    assert series(read(scratch).records[0]) == (DAYS, [2.5, 2.6])


@pytest.mark.parametrize(
    ("keys", "said"),
    [
        ({"locations": None}, "locations = "),
        ({"locations": {**F4, "file": "absent.csv"}}, "Fix file"),
        ({"locations": {**F4, "file": "../F4.csv"}}, "Give the name"),
        ({"station_column": "id"}, "is a folder"),
        ({"stations": ["F9"]}, "absent from locations"),
        ({"locations": {**F4, "crs": None}}, "not in degrees"),
    ],
)
def test_a_station_that_cannot_be_placed_is_refused(scratch, keys, said):
    (scratch / "F4.csv").write_text(ISO)
    with pytest.raises(HmpError, match=said):
        read(scratch, **keys)


def test_a_station_written_twice_is_refused():
    with pytest.raises(ValidationError, match="F4 twice"):
        FileOptions(locations=[F4, F4])
