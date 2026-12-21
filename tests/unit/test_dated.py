"""Dated forcing: the four kinds on a monthly and a daily axis, against the v2.

Expected values come from the v2 `resolve_period_values_from_forcing` run on the same records
(monthly axis January to April 2000, daily axis 1 to 5 January 2000).
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import numpy as np
import pytest
from pydantic import TypeAdapter, ValidationError

from hydromodpy.errors import ConfigError
from hydromodpy.model.dated import DatedForcing, period_values, steady_value
from hydromodpy.time import axis, undated

FORCING = TypeAdapter(DatedForcing)
MONTHLY = axis("2000-01-01", "2000-04-30", "1 month")
DAILY = axis("2000-01-01", "2000-01-05", "1 day")
DAILY_ACROSS = axis("2000-01-30", "2000-02-03", "1 day")
QUARTERS = axis("2000-01-01", "2000-12-31", "3 month")
RECORD = "date,value\n2000-01-01,10.0\n2000-01-15,13.0\n2000-02-10,20.0\n2000-03-01,7.5\n2000-04-01,9.0\n"
GAPPED = "date,value\n2000-01-01,1.0\n2000-01-02,2.5\n2000-01-03,4.0\n2000-01-05,8.0\n"
BY_MONTH = {m: m * 1.5 for m in range(1, 13)}
BY_SEASON = {"DJF": 1.0, "MAM": 2.0, "JJA": 3.0, "SON": 4.0}
PIECEWISE_CSV = [
    {
        "start": "2000-01-01",
        "end": "2000-03-01",
        "forcing": {"kind": "csv", "path_file": "rec.csv"},
    },
    {"start": "2000-03-01", "forcing": {"kind": "constant", "value": 99.0}},
]
PIECEWISE_DAILY = [
    {"start": "2000-01-01", "end": "2000-01-03", "forcing": {"kind": "constant", "value": 0.5}},
    {
        "start": "2000-01-03",
        "forcing": {"kind": "csv", "path_file": "gapped.csv", "aggregate": "last"},
    },
]

# (id, table, axis, kind, expected), the expected values from the v2.
ROWS = [
    (
        "csv mean monthly",
        {"kind": "csv", "path_file": "rec.csv"},
        MONTHLY,
        "length",
        [11.5, 20.0, 7.5, 9.0],
    ),
    (
        "csv last monthly",
        {"kind": "csv", "path_file": "rec.csv", "aggregate": "last"},
        MONTHLY,
        "length",
        [10.0, 13.0, 7.5, 9.0],
    ),
    (
        "csv mean daily",
        {"kind": "csv", "path_file": "gapped.csv"},
        DAILY,
        "length",
        [1.0, 2.5, 4.0, 4.0, 8.0],
    ),
    (
        "csv last daily",
        {"kind": "csv", "path_file": "gapped.csv", "aggregate": "last"},
        DAILY,
        "length",
        [1.0, 2.5, 4.0, 4.0, 8.0],
    ),
    ("constant", {"kind": "constant", "value": -1000.0}, MONTHLY, "length", [-1000.0] * 4),
    (
        "constant m3/day",
        {"kind": "constant", "value": -1000.0, "units": "m3/day"},
        MONTHLY,
        "discharge",
        [-0.011574074074074073] * 4,
    ),
    (
        "constant text",
        {"kind": "constant", "value": "-1000 m3/day"},
        DAILY,
        "discharge",
        [-0.011574074074074073] * 5,
    ),
    (
        "csv mm/day",
        {"kind": "csv", "path_file": "gapped.csv", "units": "mm/day"},
        DAILY,
        "velocity",
        [
            1.1574074074074074e-08,
            2.8935185185185185e-08,
            4.6296296296296295e-08,
            4.6296296296296295e-08,
            9.259259259259259e-08,
        ],
    ),
    (
        "piecewise monthly",
        {"kind": "piecewise", "segments": PIECEWISE_CSV},
        MONTHLY,
        "length",
        [11.5, 20.0, 99.0, 99.0],
    ),
    (
        "piecewise daily",
        {"kind": "piecewise", "segments": PIECEWISE_DAILY},
        DAILY,
        "length",
        [0.5, 0.5, 4.0, 4.0, 8.0],
    ),
    (
        "seasonal by month",
        {"kind": "seasonal", "by_month": BY_MONTH},
        MONTHLY,
        "length",
        [1.5, 3.0, 4.5, 6.0],
    ),
    (
        "seasonal by season",
        {"kind": "seasonal", "by_season": BY_SEASON},
        MONTHLY,
        "length",
        [1.0, 1.0, 2.0, 2.0],
    ),
    (
        "seasonal month, daily across",
        {"kind": "seasonal", "by_month": BY_MONTH},
        DAILY_ACROSS,
        "length",
        [1.5, 1.5, 3.0, 3.0, 3.0],
    ),
    (
        "seasonal season, daily across",
        {"kind": "seasonal", "by_season": BY_SEASON},
        DAILY_ACROSS,
        "length",
        [1.0] * 5,
    ),
    (
        "seasonal month, quarters",
        {"kind": "seasonal", "by_month": BY_MONTH},
        QUARTERS,
        "length",
        [3.0, 7.5, 12.0, 16.5],
    ),
    (
        "seasonal season, quarters",
        {"kind": "seasonal", "by_season": {**BY_SEASON, "SON": 4.5}},
        QUARTERS,
        "length",
        [1.3333333333333333, 2.3333333333333335, 3.5, 3.3333333333333335],
    ),
]


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    (tmp_path / "rec.csv").write_text(RECORD)
    (tmp_path / "gapped.csv").write_text(GAPPED)
    return tmp_path


@pytest.mark.parametrize(
    ("table", "time", "kind", "expected"), [r[1:] for r in ROWS], ids=[r[0] for r in ROWS]
)
def test_period_values_equal_the_v2(folder, table, time, kind, expected):
    got = period_values(FORCING.validate_python(table), time, kind, folder)
    assert got.dtype == np.float64
    assert np.array_equal(got, np.asarray(expected))


def test_the_mount_unit_is_read_when_the_forcing_names_none(folder):
    table = FORCING.validate_python({"kind": "constant", "value": -1000.0})
    got = period_values(table, MONTHLY, "discharge", folder, units="m3/day")
    assert np.array_equal(got, np.full(4, -0.011574074074074073))


def test_steady_value_is_the_length_weighted_mean():
    got = steady_value(np.array([0.1, 0.25, 0.3, 0.7]), MONTHLY)
    assert got == 0.3359504132231405
    assert steady_value(np.array([2.0]), undated()) == 2.0


def test_the_piecewise_example_05_ocean_head():
    project = Path(
        "/home/bb/.cache/hmp-frozen/74654eb1d/examples/projects/"
        "05_piezometry_in_a_heterogeneous_coastal_aquifer"
    )
    if not project.is_dir():
        pytest.skip("v2 example 05 is missing")
    config = tomllib.loads((project / "project.toml").read_text())
    time = config["simulation"]["time"]
    forcing = FORCING.validate_python(config["flow"]["bc"]["ocean"]["forcing"])
    got = period_values(
        forcing, axis(time["start_datetime"], time["end_datetime"], "1 day"), "length", project
    )
    record = np.loadtxt(
        project / "../../data/oceanic/oceanic_custom_GOUVILLE_20160101_20161231_D.csv",
        delimiter=",",
        skiprows=1,
        usecols=1,
    )
    assert got.size == 366
    assert got[0] == 0.519
    assert np.array_equal(got[1:], record[1:])


ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases/validation"
)


def _chd_west_head(inputs: np.lib.npyio.NpzFile, nper: int) -> np.ndarray:
    """Head of the first constant-head row, a period that stores none keeps the previous one."""
    stored = {
        int(m.group(1)): inputs[key]
        for key in inputs.files
        if (m := re.fullmatch(r"mf6\|gwf6\|chd_0\|stress_period_data\|(\d+)\|head", key))
    }
    head, rows = None, []
    for k in range(nper):
        head = stored.get(k, head)
        rows.append(head[0])
    return np.asarray(rows)


@pytest.mark.parametrize(
    "case",
    [
        "linearized_unconfined_boundary_piecewise_1d__modflow6",
        "linearized_unconfined_boundary_periodic_1d__modflow6",
    ],
)
def test_oracle_west_head_csv(case):
    if not (ORACLE / case / "inputs.npz").exists():
        pytest.skip("oracle case is missing")
    config = tomllib.loads((ORACLE / case / "config.toml").read_text())
    t = config["simulation"]["time"]
    time = axis(t["start_datetime"], t["end_datetime"], t["step_value"], t["step_unit"])
    forcing = FORCING.validate_python(config["flow"]["bc"]["west_side"]["forcing"])
    got = period_values(forcing, time, "length", Path("/"), coverage_policy=t["coverage_policy"])
    with np.load(ORACLE / case / "inputs.npz", allow_pickle=True) as inputs:
        assert np.array_equal(got, _chd_west_head(inputs, got.size))


def test_oracle_well_rate():
    case = "late_time_unconfined_pumping_2d__modflow6"
    if not (ORACLE / case / "inputs.npz").exists():
        pytest.skip("oracle case is missing")
    config = tomllib.loads((ORACLE / case / "config.toml").read_text())
    t = config["simulation"]["time"]
    time = axis(t["start_datetime"], t["end_datetime"], t["step_value"], t["step_unit"])
    forcing = FORCING.validate_python(config["flow"]["sinks_sources"]["wells"]["P1"]["forcing"])
    got = period_values(forcing, time, "discharge", Path("/"))
    with np.load(ORACLE / case / "inputs.npz", allow_pickle=True) as inputs:
        q = inputs["mf6|gwf6|wel_0|stress_period_data|0|q"][0]
    # The solver file keeps 16 significant digits, one ulp below the float64 value.
    assert float(f"{got[0]:.16g}") == q


# (id, table, error class, message start). A table of the TOML is refused when read
# (ValidationError) or when the periods are resolved (ConfigError E101).
READ_REFUSALS = [
    ("number as text", {"kind": "constant", "value": "2"}, "is a number written as a text"),
    (
        "unit twice",
        {"kind": "constant", "value": "2 mm/day", "units": "m/s"},
        "carries its own unit",
    ),
    (
        "unknown key",
        {"kind": "csv", "path_file": "a.csv", "fill_method": "ffill"},
        "fill_method is not read",
    ),
    ("seasonal needs one", {"kind": "seasonal"}, "requires exactly one of by_month or by_season"),
    (
        "seasonal month missing",
        {"kind": "seasonal", "by_month": {1: 1.0}},
        "seasonal by_month is missing months",
    ),
    (
        "seasonal invalid season",
        {"kind": "seasonal", "by_season": {**BY_SEASON, "XXX": 1.0}},
        "seasonal by_season has invalid seasons",
    ),
    (
        "segment end before start",
        {
            "kind": "piecewise",
            "segments": [
                {
                    "start": "2000-02-01",
                    "end": "2000-01-01",
                    "forcing": {"kind": "constant", "value": 1.0},
                }
            ],
        },
        "must be strictly after its start",
    ),
    (
        "segment bad date",
        {
            "kind": "piecewise",
            "segments": [{"start": "soon", "forcing": {"kind": "constant", "value": 1.0}}],
        },
        "is not a valid timestamp",
    ),
    (
        "segment overlap",
        {
            "kind": "piecewise",
            "segments": [
                {
                    "start": "2000-01-01",
                    "end": "2000-03-01",
                    "forcing": {"kind": "constant", "value": 1.0},
                },
                {"start": "2000-02-01", "forcing": {"kind": "constant", "value": 2.0}},
            ],
        },
        "must not precede the previous segment end",
    ),
    (
        "segment other unit",
        {
            "kind": "piecewise",
            "units": "m",
            "segments": [
                {
                    "start": "2000-01-01",
                    "forcing": {"kind": "constant", "value": 1.0, "units": "cm"},
                }
            ],
        },
        "Write units once",
    ),
]


@pytest.mark.parametrize(
    ("table", "start"), [r[1:] for r in READ_REFUSALS], ids=[r[0] for r in READ_REFUSALS]
)
def test_a_forcing_table_is_refused_when_read(table, start):
    with pytest.raises(ValidationError) as caught:
        FORCING.validate_python(table)
    assert start in str(caught.value)


RESOLVE_REFUSALS = [
    (
        "missing column",
        {"kind": "csv", "path_file": "rec.csv", "value_column": "q"},
        MONTHLY,
        "length",
        "error",
        "CSV column 'q' is missing",
    ),
    (
        "missing file",
        {"kind": "csv", "path_file": "none.csv"},
        MONTHLY,
        "length",
        "error",
        "does not exist",
    ),
    (
        "period not covered",
        {"kind": "csv", "path_file": "rec.csv"},
        axis("2000-01-01", "2000-06-30", "1 month"),
        "length",
        "error",
        "does not cover stress period(s) 4 [2000-05-01, 2000-06-01), 5 [2000-06-01",
    ),
    (
        "before the record",
        {"kind": "csv", "path_file": "rec.csv", "aggregate": "last"},
        axis("1999-12-01", "2000-01-31", "1 month"),
        "length",
        "error",
        "no value available at simulation period starting 1999-12-01",
    ),
    (
        "segments leave a period",
        {
            "kind": "piecewise",
            "segments": [{"start": "2000-03-01", "forcing": {"kind": "constant", "value": 1.0}}],
        },
        MONTHLY,
        "length",
        "error",
        "piecewise segments do not cover every stress period",
    ),
    (
        "segment csv gap",
        {
            "kind": "piecewise",
            "segments": [
                {
                    "start": "2000-01-01",
                    "end": "2000-04-01",
                    "forcing": {"kind": "csv", "path_file": "gapped.csv"},
                },
                {"start": "2000-04-01", "forcing": {"kind": "constant", "value": 1.0}},
            ],
        },
        MONTHLY,
        "length",
        "error",
        "does not cover stress period(s)",
    ),
    (
        "unit of another kind",
        {"kind": "constant", "value": 1.0, "units": "m3/day"},
        MONTHLY,
        "velocity",
        "error",
        "unit 'm3/day' is a discharge unit, not velocity",
    ),
    (
        "unknown unit",
        {"kind": "constant", "value": 1.0, "units": "furlong"},
        MONTHLY,
        "length",
        "error",
        "unit 'furlong' is unknown",
    ),
    (
        "text unit of another kind",
        {"kind": "constant", "value": "1 m"},
        MONTHLY,
        "velocity",
        "error",
        "unit 'm' is a length unit, not velocity",
    ),
]


@pytest.mark.parametrize(
    ("table", "time", "kind", "policy", "start"),
    [r[1:] for r in RESOLVE_REFUSALS],
    ids=[r[0] for r in RESOLVE_REFUSALS],
)
def test_a_forcing_is_refused_when_resolved(folder, table, time, kind, policy, start):
    with pytest.raises(ConfigError) as caught:
        period_values(
            FORCING.validate_python(table), time, kind, folder, coverage_policy=policy, label="well"
        )
    assert caught.value.code == "E101"
    assert start in str(caught.value)


def test_a_dated_forcing_needs_the_time_section(folder):
    with pytest.raises(ConfigError, match="a csv forcing needs"):
        period_values(
            FORCING.validate_python({"kind": "csv", "path_file": "rec.csv"}),
            undated(),
            "length",
            folder,
        )
    assert period_values(
        FORCING.validate_python({"kind": "constant", "value": 2.0}), undated(), "length", folder
    ).tolist() == [2.0]


def test_the_coverage_policy_ignore_takes_the_nearest_sample(folder):
    table = FORCING.validate_python({"kind": "csv", "path_file": "rec.csv"})
    got = period_values(
        table,
        axis("2000-01-01", "2000-06-30", "1 month"),
        "length",
        folder,
        coverage_policy="ignore",
    )
    assert got.tolist() == [11.5, 20.0, 7.5, 9.0, 9.0, 9.0]
    with pytest.warns(UserWarning, match="take the nearest sample"):
        period_values(
            table,
            axis("2000-01-01", "2000-06-30", "1 month"),
            "length",
            folder,
            coverage_policy="warn",
        )
