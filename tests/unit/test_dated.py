"""Dated forcing: four kinds, unit conversion, refusals and volume conservation."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import TypeAdapter, ValidationError

from hydromodpy.errors import ConfigError
from hydromodpy.model.dated import DatedForcing, period_values
from hydromodpy.time import axis, lengths, undated

FORCING = TypeAdapter(DatedForcing)
MONTHLY = axis("2000-01-01", "2000-04-30", "1 month")
DAILY = axis("2000-01-01", "2000-01-05", "1 day")
DAILY_ACROSS = axis("2000-01-30", "2000-02-03", "1 day")
QUARTERS = axis("2000-01-01", "2000-12-31", "3 month")
DAY = 86400.0
MM = 1e-3 / DAY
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
        [-1000.0 / DAY] * 4,
    ),
    (
        "constant text",
        {"kind": "constant", "value": "-1000 m3/day"},
        DAILY,
        "discharge",
        [-1000.0 / DAY] * 5,
    ),
    (
        "csv mm/day",
        {"kind": "csv", "path_file": "gapped.csv", "units": "mm/day"},
        DAILY,
        "velocity",
        [1.0 * MM, 2.5 * MM, 4.0 * MM, 4.0 * MM, 8.0 * MM],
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
        "seasonal month daily across",
        {"kind": "seasonal", "by_month": BY_MONTH},
        DAILY_ACROSS,
        "length",
        [1.5, 1.5, 3.0, 3.0, 3.0],
    ),
    (
        "seasonal season daily across",
        {"kind": "seasonal", "by_season": BY_SEASON},
        DAILY_ACROSS,
        "length",
        [1.0] * 5,
    ),
    (
        "seasonal month quarters",
        {"kind": "seasonal", "by_month": BY_MONTH},
        QUARTERS,
        "length",
        [3.0, 7.5, 12.0, 16.5],
    ),
    (
        "seasonal season quarters",
        {"kind": "seasonal", "by_season": {**BY_SEASON, "SON": 4.5}},
        QUARTERS,
        "length",
        [4 / 3, 7 / 3, 3.5, 10 / 3],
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
def test_period_values(folder, table, time, kind, expected):
    got = period_values(FORCING.validate_python(table), time, kind, folder)
    assert got.dtype == np.float64
    np.testing.assert_allclose(got, expected, rtol=1e-15)


def test_a_rate_in_m3_per_day_is_read_in_m3_per_second(folder):
    table = FORCING.validate_python({"kind": "constant", "value": -1000.0})
    np.testing.assert_allclose(
        period_values(table, MONTHLY, "discharge", folder, units="m3/day"),
        np.full(4, -1000.0 / DAY),
        rtol=1e-15,
    )


@settings(max_examples=30, deadline=None)
@given(
    step_days=st.sampled_from([1, 2, 3, 4, 6, 12]),
    daily_rates=st.lists(
        st.floats(min_value=-100.0, max_value=100.0, allow_nan=False, allow_infinity=False),
        min_size=12,
        max_size=12,
    ),
)
def test_dated_resampling_preserves_volume_on_any_time_axis(
    tmp_path_factory, step_days, daily_rates
):
    # A daily record resampled onto any divisor-length period axis preserves sum(rate * dt).
    folder = tmp_path_factory.mktemp("vol")
    dates = np.arange(np.datetime64("2020-01-01"), np.datetime64("2020-01-13"))
    lines = ["date,value"] + [f"{d},{v}" for d, v in zip(dates, daily_rates, strict=True)]
    (folder / "series.csv").write_text("\n".join(lines) + "\n")
    time = axis("2020-01-01", "2020-01-12", step_days, "day")
    forcing = FORCING.validate_python({"kind": "csv", "path_file": "series.csv", "units": "m3/day"})
    resampled = period_values(forcing, time, "discharge", folder)
    volume_resampled = float(np.dot(resampled, lengths(time)))
    volume_original = float(np.sum(daily_rates))  # m3/day * 1 day = m3
    assert volume_resampled == pytest.approx(volume_original, rel=1e-12, abs=1e-12)


# -- refusals -------------------------------------------------------------------------------

READ_REFUSALS = [
    ("number as text", {"kind": "constant", "value": "2"}, "bare number as text"),
    ("unit twice", {"kind": "constant", "value": "2 mm/day", "units": "m/s"}, "carries a unit"),
    ("fill_method", {"kind": "csv", "path_file": "a.csv", "fill_method": "ffill"}, "fill_method"),
    ("seasonal needs one", {"kind": "seasonal"}, "by_month or by_season"),
    ("seasonal missing month", {"kind": "seasonal", "by_month": {1: 1.0}}, "missing months"),
    (
        "seasonal bad season",
        {"kind": "seasonal", "by_season": {**BY_SEASON, "XXX": 1.0}},
        "invalid seasons",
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
        "strictly after",
    ),
    (
        "segment bad date",
        {
            "kind": "piecewise",
            "segments": [{"start": "soon", "forcing": {"kind": "constant", "value": 1.0}}],
        },
        "valid timestamp",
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
        "must not precede",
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
        "write units once",
    ),
]


@pytest.mark.parametrize(
    ("table", "word"), [r[1:] for r in READ_REFUSALS], ids=[r[0] for r in READ_REFUSALS]
)
def test_forcing_table_refused_at_validation(table, word):
    with pytest.raises(ValidationError) as caught:
        FORCING.validate_python(table)
    assert word in str(caught.value)


RESOLVE_REFUSALS = [
    (
        "missing column",
        {"kind": "csv", "path_file": "rec.csv", "value_column": "q"},
        MONTHLY,
        "length",
        "error",
    ),
    ("missing file", {"kind": "csv", "path_file": "none.csv"}, MONTHLY, "length", "error"),
    (
        "period uncovered",
        {"kind": "csv", "path_file": "rec.csv"},
        axis("2000-01-01", "2000-06-30", "1 month"),
        "length",
        "error",
    ),
    (
        "before record",
        {"kind": "csv", "path_file": "rec.csv", "aggregate": "last"},
        axis("1999-12-01", "2000-01-31", "1 month"),
        "length",
        "error",
    ),
    (
        "segments miss start",
        {
            "kind": "piecewise",
            "segments": [{"start": "2000-03-01", "forcing": {"kind": "constant", "value": 1.0}}],
        },
        MONTHLY,
        "length",
        "error",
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
    ),
    (
        "wrong unit kind",
        {"kind": "constant", "value": 1.0, "units": "m3/day"},
        MONTHLY,
        "velocity",
        "error",
    ),
    (
        "unknown unit",
        {"kind": "constant", "value": 1.0, "units": "furlong"},
        MONTHLY,
        "length",
        "error",
    ),
    ("wrong inline unit", {"kind": "constant", "value": "1 m"}, MONTHLY, "velocity", "error"),
]


@pytest.mark.parametrize(
    ("table", "time", "kind", "policy"),
    [r[1:] for r in RESOLVE_REFUSALS],
    ids=[r[0] for r in RESOLVE_REFUSALS],
)
def test_forcing_refused_at_resolution(folder, table, time, kind, policy):
    with pytest.raises(ConfigError) as caught:
        period_values(
            FORCING.validate_python(table), time, kind, folder, coverage_policy=policy, label="well"
        )
    assert caught.value.code == "E101"


def test_undated_and_coverage_policies(folder):
    with pytest.raises(ConfigError) as caught:
        period_values(
            FORCING.validate_python({"kind": "csv", "path_file": "rec.csv"}),
            undated(),
            "length",
            folder,
        )
    assert caught.value.code == "E101"
    assert period_values(
        FORCING.validate_python({"kind": "constant", "value": 2.0}), undated(), "length", folder
    ).tolist() == [2.0]

    table = FORCING.validate_python({"kind": "csv", "path_file": "rec.csv"})
    long_axis = axis("2000-01-01", "2000-06-30", "1 month")
    assert period_values(table, long_axis, "length", folder, coverage_policy="ignore").tolist() == [
        11.5,
        20.0,
        7.5,
        9.0,
        9.0,
        9.0,
    ]
    with pytest.warns(UserWarning, match="nearest sample"):
        period_values(table, long_axis, "length", folder, coverage_policy="warn")
