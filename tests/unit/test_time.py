"""The period axis: lengths that sum to the window, a date that round trips, forcing coverage.

A period is half open, [start, end), and its stamp is its end; the user writes the last day
included. The property tests draw a random window in days and check the laws: the period
lengths are positive and sum to the window, the axis holds its start and its exclusive end,
and every stamp of the axis reads back the period it closes. The rows hold the calendar
steps, the steady regimes, the refusals and the special cases, with the reason in the name.
"""

from __future__ import annotations

import datetime as dt

import numpy as np
import pandas as pd
import pytest
from hypothesis import given
from hypothesis import strategies as st

from hydromodpy import time as hmp_time

EPOCH = np.datetime64("2000-01-01", "s")


def window(start_offset: int, step: int, n: int):
    """The axis of a window of n periods of `step` days, from EPOCH + start_offset days."""
    start = EPOCH + np.timedelta64(start_offset, "D")
    end_inclusive = start + np.timedelta64(n * step - 1, "D")
    return start, end_inclusive, hmp_time.axis(start, end_inclusive, step, "day")


@given(start_offset=st.integers(0, 20000), step=st.integers(1, 30), n=st.integers(1, 60))
def test_the_period_lengths_are_positive_and_sum_to_the_window(start_offset, step, n):
    start, end, a = window(start_offset, step, n)
    lengths = hmp_time.lengths(a)
    assert (lengths > 0).all()
    duration = (end + np.timedelta64(1, "D") - start) / np.timedelta64(1, "s")
    assert lengths.sum() == pytest.approx(duration, rel=1e-12)


@given(start_offset=st.integers(0, 20000), step=st.integers(1, 30), n=st.integers(1, 60))
def test_the_axis_holds_the_start_and_the_exclusive_end_of_the_window(start_offset, step, n):
    start, end, a = window(start_offset, step, n)
    assert hmp_time.starts(a)[0] == start
    assert a.ends[-1] == end + np.timedelta64(1, "D")
    assert hmp_time.starts(a)[1:].tolist() == a.ends[:-1].tolist()


@given(start_offset=st.integers(0, 20000), step=st.integers(1, 30), n=st.integers(1, 60))
def test_a_date_round_trips_through_the_axis(start_offset, step, n):
    _, _, a = window(start_offset, step, n)
    assert [hmp_time.select(a, end) for end in a.ends] == list(range(a.ends.size))
    assert hmp_time.select(a, a.start) == 0


@given(step=st.integers(1, 10), n=st.integers(1, 40), value=st.floats(-1e3, 1e3, allow_nan=False))
def test_a_daily_record_over_the_window_covers_it_and_means_itself(step, n, value):
    start, end, a = window(0, step, n)
    stamps = pd.date_range(start, end + np.timedelta64(1, "D"), freq="D")
    assert hmp_time.covers(a, stamps)
    means = hmp_time.mean_on_periods(a, stamps, np.full(stamps.size, value))
    np.testing.assert_allclose(means, value, rtol=1e-12)


# Calendar steps: 31 January plus one month is 28 February, so the next edge is 31 March.
@pytest.mark.parametrize(
    ("start", "end", "value", "unit", "ends"),
    [
        ("2001-01-31", "2001-03-30", 1, "month", ["2001-02-28T00:00:00", "2001-03-31T00:00:00"]),
        (
            "2001-01-01",
            "2002-12-31",
            6,
            "month",
            [
                "2001-07-01T00:00:00",
                "2002-01-01T00:00:00",
                "2002-07-01T00:00:00",
                "2003-01-01T00:00:00",
            ],
        ),
        (
            "2001-01-01 00:00",
            "2001-01-01 05:00",
            2,
            "hour",
            ["2001-01-01T02:00:00", "2001-01-01T04:00:00", "2001-01-01T06:00:00"],
        ),
    ],
    ids=["january_plus_one_month_is_february", "half_year_steps", "hourly_window"],
)
def test_calendar_and_hourly_windows_cut_on_the_calendar(start, end, value, unit, ends):
    a = hmp_time.axis(start, end, value, unit)
    assert [str(e) for e in a.ends] == ends
    assert (hmp_time.lengths(a) > 0).all()


@pytest.mark.parametrize(
    ("args", "match"),
    [
        (("2001-01-31", "2001-06-30", 1, "month"), "whole number of month steps"),
        (("2003-01-01", "2003-01-20", 3, "day"), "whole number of day steps"),
        (("2003-01-05", "2003-01-01", 1, "day"), "end is before start"),
        (("2003-01-01", "2003-01-20", 1, None), "no unit"),
        (("2003-01-01", "2003-01-20", 0, "day"), "positive integer"),
        (("2003-01-01", "2003-01-20", 1.5, "day"), "positive integer"),
        (("2003-01-01", "2003-01-20", True, "day"), "positive integer"),
        (("2003-01-01", "2003-01-20", 1, "week"), "one of: hour, day, month, year"),
        (("2003-01-01", "2003-01-20", "2 day", "month"), "conflicts"),
        (("not a date", "2003-01-20", 1, "day"), "not a date"),
    ],
)
def test_a_bad_window_is_refused(args, match):
    with pytest.raises(ValueError, match=match):
        hmp_time.axis(*args)


def test_the_steady_regime_is_one_steady_period_over_the_window():
    a = hmp_time.axis("2001-01-01", "2001-12-31", 7, "day", steady=True)
    assert a.ends.size == 1
    assert a.steady.tolist() == [True]
    assert hmp_time.lengths(a).tolist() == [31536000.0]  # 2001 is not a leap year


def test_first_period_steady_marks_only_period_zero():
    a = hmp_time.axis("2003-01-01", "2003-01-20", 5, "day", first_period_steady=True)
    assert a.steady.tolist() == [True, False, False, False]


FIVE_DAY = hmp_time.axis("2003-01-01", "2003-01-20", 5, "day")


@pytest.mark.parametrize(
    ("when", "index"),
    [
        ("2003-01-01", 0),
        ("2003-01-06", 0),  # a date equal to a stamp reads the period that stamp closes
        ("2003-01-07", 1),
        ("2003-01-21", 3),
        (dt.date(2003, 1, 11), 1),
        ("first", 0),
        ("last", 3),
        (2, 2),
        (-1, 3),
    ],
)
def test_select_reads_the_period_that_holds_a_date(when, index):
    assert hmp_time.select(FIVE_DAY, when) == index


@pytest.mark.parametrize(
    ("when", "match"),
    [
        ("2002-12-31", "outside the record"),
        ("2003-01-22", "outside the record"),
        ("now", "not a date"),
        (4, "out of range"),
        (1.5, "not a date"),
        (True, "not a date"),
    ],
)
def test_select_refuses_what_it_cannot_read(when, match):
    with pytest.raises(ValueError, match=match):
        hmp_time.select(FIVE_DAY, when)


def test_a_record_that_starts_after_the_first_period_is_not_covered():
    stamps = pd.date_range("2003-01-03", periods=10, freq="D")
    assert not hmp_time.covers(FIVE_DAY, stamps)


def test_covers_refuses_a_record_stopping_inside_a_period_or_holding_a_long_hole():
    monthly = hmp_time.axis("2020-01-01", "2020-02-29", 1, "month")
    assert hmp_time.covers(monthly, pd.date_range("2020-01-01", "2020-02-29", freq="D"))
    assert hmp_time.covers(monthly, pd.date_range("2020-01-31", periods=2, freq="ME"))
    assert not hmp_time.covers(monthly, pd.date_range("2020-01-01", "2020-02-03", freq="D"))

    daily = hmp_time.axis("2020-01-01", "2020-12-31", 1, "day")
    assert hmp_time.covers(daily, pd.date_range("2020-01-01", periods=12, freq="MS"))
    assert hmp_time.covers(daily, pd.date_range("2020-01-31", periods=12, freq="ME"))
    with_hole = pd.date_range("2020-01-01", "2020-01-31", freq="D").append(
        pd.date_range("2020-12-01", "2020-12-31", freq="D")
    )
    assert not hmp_time.covers(daily, with_hole)
    # One missing day (one step) still passes; two missing days (longer than one step) fail.
    short = hmp_time.axis("2020-01-01", "2020-01-06", 1, "day")
    assert hmp_time.covers(
        short,
        pd.DatetimeIndex(["2020-01-01", "2020-01-02", "2020-01-03", "2020-01-05", "2020-01-06"]),
    )
    assert not hmp_time.covers(
        short, pd.DatetimeIndex(["2020-01-01", "2020-01-02", "2020-01-03", "2020-01-06"])
    )


def test_observed_on_periods_holds_month_end_and_year_end_stamps_over_their_span():
    daily_q1 = hmp_time.axis("2020-01-01", "2020-03-31", 1, "day")
    stamps_me = pd.date_range("2020-01-31", periods=3, freq="ME")
    got = hmp_time.observed_on_periods(
        hmp_time.starts(daily_q1), daily_q1.ends, stamps_me, [1.0, 2.0, 3.0], "mean"
    )
    assert np.isfinite(got).all()
    assert got[0] == 1.0 and got[30] == 1.0 and got[31] == 2.0 and got[60] == 3.0 and got[-1] == 3.0

    monthly_2y = hmp_time.axis("2020-01-01", "2021-12-31", 1, "month")
    stamps_ye = pd.date_range("2020-12-31", periods=2, freq="YE")
    got_y = hmp_time.observed_on_periods(
        hmp_time.starts(monthly_2y), monthly_2y.ends, stamps_ye, [10.0, 20.0], "mean"
    )
    np.testing.assert_allclose(got_y, [10.0] * 12 + [20.0] * 12)


@pytest.mark.parametrize(
    ("stamps", "match"),
    [
        (pd.DatetimeIndex([]), "at least one sample"),
        (pd.DatetimeIndex(["2003-01-03", "2003-01-01"]), "sorted"),
    ],
)
def test_a_bad_record_is_refused(stamps, match):
    with pytest.raises(ValueError, match=match):
        hmp_time.covers(FIVE_DAY, stamps)


def test_values_and_stamps_must_pair():
    with pytest.raises(ValueError, match="values for"):
        hmp_time.mean_on_periods(FIVE_DAY, pd.date_range("2003-01-01", periods=3), [1.0, 2.0])


def test_an_axis_refuses_inconsistent_arrays():
    ok = hmp_time.axis("2003-01-01", "2003-01-05", 1, "day")
    with pytest.raises(ValueError, match="one end"):
        hmp_time.TimeAxis(ok.start, ok.ends, ok.steady[:2], ok.nstp, ok.tsmult)
    with pytest.raises(ValueError, match="increase"):
        hmp_time.TimeAxis(ok.start, ok.ends[::-1], ok.steady, ok.nstp, ok.tsmult)
