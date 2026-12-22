"""A `Series` on the periods: its six ways, the unit, the refusals and volume conservation."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from hydromodpy.errors import ConfigError
from hydromodpy.model.dated import Series, period_values
from hydromodpy.time import axis, lengths, undated

MONTHLY = axis("2000-01-01", "2000-04-30", "1 month")
DAILY = axis("2000-01-01", "2000-01-05", "1 day")
DAILY_ACROSS = axis("2000-01-30", "2000-02-03", "1 day")
QUARTERS = axis("2000-01-01", "2000-12-31", "3 month")
DAY = 86400.0
MM = 1e-3 / DAY
RECORD = "date,value\n2000-01-01,10.0\n2000-01-15,13.0\n2000-02-10,20.0\n2000-03-01,7.5\n2000-04-01,9.0\n"
GAPPED = "date,value\n2000-01-01,1.0\n2000-01-02,2.5\n2000-01-03,4.0\n2000-01-05,8.0\n"
BY_MONTH = [m * 1.5 for m in range(1, 13)]
BY_SEASON = {"winter": 1.0, "spring": 2.0, "summer": 3.0, "autumn": 4.0}
PIECES_RECORD = [
    {"start": "2000-01-01", "end": "2000-03-01", "path": "rec.csv"},
    {"start": "2000-03-01", "value": 99.0},
]
PIECES_DAILY = [
    {"start": "2000-01-01", "end": "2000-01-03", "value": 0.5},
    {"start": "2000-01-03", "path": "gapped.csv", "on_period": "last"},
]

ROWS = [
    ("record mean monthly", {"path": "rec.csv"}, MONTHLY, "length", [11.5, 20.0, 7.5, 9.0]),
    (
        "record last monthly",
        {"path": "rec.csv", "on_period": "last"},
        MONTHLY,
        "length",
        [10.0, 13.0, 7.5, 9.0],
    ),
    ("record mean daily", {"path": "gapped.csv"}, DAILY, "length", [1.0, 2.5, 4.0, 4.0, 8.0]),
    (
        "record last daily",
        {"path": "gapped.csv", "on_period": "last"},
        DAILY,
        "length",
        [1.0, 2.5, 4.0, 4.0, 8.0],
    ),
    ("one value", -1000.0, MONTHLY, "length", [-1000.0] * 4),
    (
        "one value and its unit",
        {"value": -1000.0, "unit": "m3/day"},
        MONTHLY,
        "discharge",
        [-1000.0 / DAY] * 4,
    ),
    ("a text", "-1000 m3/day", DAILY, "discharge", [-1000.0 / DAY] * 5),
    ("one per period", [1.0, 2.0, 3.0, 4.0], MONTHLY, "length", [1.0, 2.0, 3.0, 4.0]),
    (
        "record mm/day",
        {"path": "gapped.csv", "unit": "mm/day"},
        DAILY,
        "velocity",
        [1.0 * MM, 2.5 * MM, 4.0 * MM, 4.0 * MM, 8.0 * MM],
    ),
    ("pieces monthly", {"pieces": PIECES_RECORD}, MONTHLY, "length", [11.5, 20.0, 99.0, 99.0]),
    ("pieces daily", {"pieces": PIECES_DAILY}, DAILY, "length", [0.5, 0.5, 4.0, 4.0, 8.0]),
    ("by month", {"by_month": BY_MONTH}, MONTHLY, "length", [1.5, 3.0, 4.5, 6.0]),
    ("by season", {"by_season": BY_SEASON}, MONTHLY, "length", [1.0, 1.0, 2.0, 2.0]),
    (
        "by month daily across",
        {"by_month": BY_MONTH},
        DAILY_ACROSS,
        "length",
        [1.5, 1.5, 3.0, 3.0, 3.0],
    ),
    ("by season daily across", {"by_season": BY_SEASON}, DAILY_ACROSS, "length", [1.0] * 5),
    ("by month quarters", {"by_month": BY_MONTH}, QUARTERS, "length", [3.0, 7.5, 12.0, 16.5]),
    (
        "by season quarters",
        {"by_season": BY_SEASON | {"autumn": 4.5}},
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


def read(table) -> Series:
    return Series.model_validate(table)


@pytest.mark.parametrize(
    ("table", "time", "kind", "expected"), [r[1:] for r in ROWS], ids=[r[0] for r in ROWS]
)
def test_period_values(folder, table, time, kind, expected):
    got = period_values(read(table), time, kind, folder)
    assert got.dtype == np.float64
    np.testing.assert_allclose(got, expected, rtol=1e-15)


def test_only_one_value_is_constant():
    assert read(1.0).constant
    assert not read([1.0]).constant
    assert not read({"pieces": [{"start": "2000-01-01", "value": 1.0}]}).constant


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
    series = read({"path": "series.csv", "unit": "m3/day"})
    resampled = period_values(series, time, "discharge", folder)
    volume_resampled = float(np.dot(resampled, lengths(time)))
    volume_original = float(np.sum(daily_rates))  # m3/day * 1 day = m3
    assert volume_resampled == pytest.approx(volume_original, rel=1e-12, abs=1e-12)


# -- refusals -------------------------------------------------------------------------------

READ_REFUSALS = [
    ("nothing", {}, "give a value"),
    ("two ways", {"value": 1.0, "path": "a.csv"}, "keep one"),
    ("unit twice", {"value": "2 mm/day", "unit": "m/s"}, "takes no unit"),
    ("unknown key", {"path": "a.csv", "fill_method": "ffill"}, "fill_method"),
    ("months", {"by_month": [1.0]}, "by_month"),
    ("a season missing", {"by_season": {"winter": 1.0}}, "by_season"),
    ("a bad season", {"by_season": BY_SEASON | {"XXX": 1.0}}, "by_season"),
    (
        "piece end before start",
        {"pieces": [{"start": "2000-02-01", "end": "2000-01-01", "value": 1.0}]},
        "ends after it starts",
    ),
    ("piece bad date", {"pieces": [{"start": "soon", "value": 1.0}]}, "start"),
    ("piece empty", {"pieces": [{"start": "2000-01-01"}]}, "give the piece"),
    ("piece per period", {"pieces": [{"start": "2000-01-01", "values": [1.0]}]}, "per period"),
    (
        "piece unit",
        {"pieces": [{"start": "2000-01-01", "value": 1.0, "unit": "cm"}]},
        "unit",
    ),
    (
        "pieces overlap",
        {
            "pieces": [
                {"start": "2000-01-01", "end": "2000-03-01", "value": 1.0},
                {"start": "2000-02-01", "value": 2.0},
            ]
        },
        "without overlap",
    ),
]


@pytest.mark.parametrize(
    ("table", "word"), [r[1:] for r in READ_REFUSALS], ids=[r[0] for r in READ_REFUSALS]
)
def test_a_series_refused_at_validation(table, word):
    with pytest.raises(ValidationError) as caught:
        read(table)
    assert word in str(caught.value)


RESOLVE_REFUSALS = [
    ("missing column", {"path": "rec.csv", "value_column": "q"}, MONTHLY, "length"),
    ("missing file", {"path": "none.csv"}, MONTHLY, "length"),
    (
        "period uncovered",
        {"path": "rec.csv"},
        axis("2000-01-01", "2000-06-30", "1 month"),
        "length",
    ),
    (
        "before record",
        {"path": "rec.csv", "on_period": "last"},
        axis("1999-12-01", "2000-01-31", "1 month"),
        "length",
    ),
    ("pieces miss start", {"pieces": [{"start": "2000-03-01", "value": 1.0}]}, MONTHLY, "length"),
    (
        "piece record gap",
        {
            "pieces": [
                {"start": "2000-01-01", "end": "2000-04-01", "path": "gapped.csv"},
                {"start": "2000-04-01", "value": 1.0},
            ]
        },
        MONTHLY,
        "length",
    ),
    ("values short", [1.0, 2.0], MONTHLY, "length"),
    ("one value in a list", [1.0], MONTHLY, "length"),
    ("wrong unit kind", {"value": 1.0, "unit": "m3/day"}, MONTHLY, "velocity"),
    ("unknown unit", {"value": 1.0, "unit": "furlong"}, MONTHLY, "length"),
    ("wrong inline unit", "1 m", MONTHLY, "velocity"),
    ("undated record", {"path": "rec.csv"}, undated(), "length"),
]


@pytest.mark.parametrize(
    ("table", "time", "kind"),
    [r[1:] for r in RESOLVE_REFUSALS],
    ids=[r[0] for r in RESOLVE_REFUSALS],
)
def test_a_series_refused_on_the_periods(folder, table, time, kind):
    with pytest.raises(ConfigError) as caught:
        period_values(read(table), time, kind, folder, label="model.wells.w.rate")
    assert caught.value.code == "E101"
    assert "model.wells.w.rate" in str(caught.value)


def test_undated_and_coverage_policies(folder):
    assert period_values(read(2.0), undated(), "length", folder).tolist() == [2.0]
    record = read({"path": "rec.csv"})
    long_axis = axis("2000-01-01", "2000-06-30", "1 month")
    held = [11.5, 20.0, 7.5, 9.0, 9.0, 9.0]
    got = period_values(record, long_axis, "length", folder, coverage_policy="ignore")
    assert got.tolist() == held
    with pytest.warns(UserWarning, match="nearest sample"):
        period_values(record, long_axis, "length", folder, coverage_policy="warn")


def test_a_piece_start_is_a_date():
    assert read({"pieces": [{"start": "2000-01-01", "value": 1.0}]}).pieces[0].start == datetime(
        2000, 1, 1
    )
