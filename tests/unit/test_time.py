"""K03, K04: the period axis cut from [simulation.time], date selection, forcing coverage."""

import datetime as dt

import numpy as np
import pandas as pd
import pytest

from hydromodpy import time as hmp_time

# (start, end included, step_value, step_unit, number of periods, last exclusive end,
# first period lengths in seconds). From the v2 resolve_simulation_time_grid
# (core/time/window.py); the first two rows are the oracle demos.
CUTS = [
    ("2000-01-01", "2000-12-31", 1, "year", 1, "2001-01-01", [31622400.0]),
    ("2003-01-01", "2003-01-20", 1, "day", 20, "2003-01-21", [86400.0] * 3),
    ("2003-01-01", "2003-01-20", 5, "day", 4, "2003-01-21", [432000.0] * 3),
    ("2001-01-01", "2002-12-31", 6, "month", 4, "2003-01-01", [15638400.0, 15897600.0, 15638400.0]),
    ("2001-01-01", "2001-01-31", 1, "month", 1, "2001-02-01", [2678400.0]),
    ("2001-01-01 00:00", "2001-01-01 05:00", 2, "hour", 3, "2001-01-01T06:00", [7200.0] * 3),
]


@pytest.mark.parametrize(("start", "end", "value", "unit", "n", "last", "lens"), CUTS)
def test_axis_matches_the_v2_periods(start, end, value, unit, n, last, lens):
    a = hmp_time.axis(start, end, value, unit)
    assert a.ends.size == n
    assert a.ends[-1] == np.datetime64(last, "s")
    np.testing.assert_array_equal(hmp_time.lengths(a)[:3], lens)
    assert hmp_time.starts(a)[0] == np.datetime64(start, "s")
    assert hmp_time.starts(a)[1:].tolist() == a.ends[:-1].tolist()
    assert not a.steady.any()
    assert (a.nstp == 1).all()
    assert (a.tsmult == 1.0).all()


def test_ends_are_the_days_of_the_one_day_axis_and_int_seconds():
    a = hmp_time.axis("2003-01-01", "2003-01-20", 1, "day")
    assert a.ends.tolist()[0] == dt.datetime(2003, 1, 2)
    assert a.ends.tolist()[-1] == dt.datetime(2003, 1, 21)
    assert hmp_time.ends_epoch_s(a)[-1] == 1043107200  # 2003-01-21T00:00:00Z
    assert hmp_time.ends_epoch_s(a).dtype == np.int64


def test_the_five_day_axis_ends_on_the_sixth_eleventh_sixteenth_and_twenty_first():
    a = hmp_time.axis("2003-01-01", "2003-01-20", 5, "day")
    assert [str(e)[:10] for e in a.ends] == ["2003-01-06", "2003-01-11", "2003-01-16", "2003-01-21"]


@pytest.mark.parametrize(
    "inputs",
    [
        (dt.datetime(2003, 1, 1), dt.datetime(2003, 1, 20), "5 day", None),
        (dt.date(2003, 1, 1), pd.Timestamp("2003-01-20"), 5, "days"),
        ("2003-01-01", np.datetime64("2003-01-20"), "5 d", "day"),
        ("2003-01-01T00:00:00+00:00", "2003-01-20", 5.0, "d"),
    ],
)
def test_axis_reads_dates_and_steps_in_the_forms_toml_gives(inputs):
    a = hmp_time.axis(*inputs)
    assert a.ends.size == 4
    assert a.ends[-1] == np.datetime64("2003-01-21", "s")


@pytest.mark.parametrize(
    ("args", "match"),
    [
        (("2001-01-31", "2001-06-30", 1, "month"), "whole number of month steps"),
        (("2003-01-01", "2003-01-20", 3, "day"), "whole number of day steps"),
        (("2003-01-05", "2003-01-01", 1, "day"), "greater than or equal"),
        (("2003-01-01", "2003-01-20", 1, None), "no unit"),
        (("2003-01-01", "2003-01-20", 0, "day"), "positive integer"),
        (("2003-01-01", "2003-01-20", 1.5, "day"), "positive integer"),
        (("2003-01-01", "2003-01-20", True, "day"), "positive integer"),
        (("2003-01-01", "2003-01-20", 1, "week"), "one of: hour, day, month, year"),
        (("2003-01-01", "2003-01-20", "2 day", "month"), "conflicts"),
        (("not a date", "2003-01-20", 1, "day"), "not a date"),
    ],
)
def test_axis_refusals(args, match):
    with pytest.raises(ValueError, match=match):
        hmp_time.axis(*args)


def test_the_steady_regime_is_one_steady_period_over_the_window():
    # v2 _one_period_over_the_window: the step is not read, so a step that would not fit passes.
    a = hmp_time.axis("2001-01-01", "2001-12-31", 7, "day", steady=True)
    assert a.ends.size == 1
    assert a.steady.tolist() == [True]
    assert hmp_time.lengths(a).tolist() == [31536000.0]


def test_first_period_steady_marks_only_period_zero():
    a = hmp_time.axis("2003-01-01", "2003-01-20", 5, "day", first_period_steady=True)
    assert a.steady.tolist() == [True, False, False, False]


@pytest.mark.parametrize(
    ("when", "index"),
    [
        ("2003-01-01", 0),
        ("2003-01-05", 0),
        ("2003-01-06", 0),  # a date equal to a stamp reads the period that stamp closes
        ("2003-01-07", 1),
        ("2003-01-10 12:00", 1),
        ("2003-01-21", 3),
        (dt.date(2003, 1, 11), 1),
        ("first", 0),
        ("last", 3),
        (2, 2),
        (-1, 3),
    ],
)
def test_select_reads_the_period_that_holds_a_date(when, index):
    # v2 core/time/selection.py resolve_instant, on the five-day axis.
    a = hmp_time.axis("2003-01-01", "2003-01-20", 5, "day")
    assert hmp_time.select(a, when) == index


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
def test_select_refusals(when, match):
    a = hmp_time.axis("2003-01-01", "2003-01-20", 5, "day")
    with pytest.raises(ValueError, match=match):
        hmp_time.select(a, when)


def test_a_steady_axis_reads_every_date_as_period_zero():
    a = hmp_time.axis("2001-01-01", "2001-12-31", 1, "day", steady=True)
    assert hmp_time.select(a, "2001-07-01") == 0


FIVE_DAY = hmp_time.axis("2003-01-01", "2003-01-20", 5, "day")
MONTHLY_AXIS = hmp_time.axis("2001-01-01", "2001-12-31", 3, "month")

# (axis, stamps, covered, values on the first four periods). Values are
# arange(n) * 10 + 1 for a record on the five-day axis. From the v2
# core/time/coverage.py samples_by_period and PeriodSamples.value_of.
RECORDS = [
    (FIVE_DAY, pd.date_range("2003-01-01", periods=20, freq="D"), True, [21, 71, 121, 171]),
    (FIVE_DAY, pd.date_range("2003-01-03", periods=10, freq="D"), False, [11, 51, 86, 91]),
    (FIVE_DAY, pd.date_range("2002-12-01", periods=2, freq="MS"), True, [11, 11, 11, 11]),
    (FIVE_DAY, pd.date_range("2003-01-01", periods=3, freq="5D"), False, [1, 11, 21, 21]),
    (FIVE_DAY, pd.DatetimeIndex(["2003-01-02"]), True, [1, 1, 1, 1]),
    (FIVE_DAY, pd.date_range("2003-01-01", periods=3, freq="MS"), True, [1, 1, 1, 1]),
]


@pytest.mark.parametrize(("ax", "stamps", "covered", "expected"), RECORDS)
def test_covers_and_mean_follow_the_v2_forcing_rule(ax, stamps, covered, expected):
    values = np.arange(len(stamps), dtype=float) * 10 + 1
    assert hmp_time.covers(ax, stamps) is covered
    np.testing.assert_array_equal(hmp_time.mean_on_periods(ax, stamps, values)[:4], expected)


# A calendar record counts each sample by the days of its month or year. Values are
# arange(n) ** 2 + 1. From the v2 samples_by_period on a quarterly axis of 2001.
CALENDAR = [
    (pd.date_range("2001-01-01", periods=12, freq="MS"), True,
     [2.688888888888889, 17.65934065934066, 50.51086956521739, 101.67391304347827]),
    (pd.date_range("2001-01-31", periods=12, freq="ME"), True,
     [2.688888888888889, 17.65934065934066, 50.51086956521739, 101.67391304347827]),
    (pd.date_range("2001-01-01", periods=3, freq="YS"), True, [1.0, 1.0, 1.0, 1.0]),
    (pd.date_range("2001-02-01", periods=6, freq="MS"), False,
     [1.5254237288135593, 10.659340659340659, 26.0, 26.0]),
]  # fmt: skip


@pytest.mark.parametrize(("stamps", "covered", "expected"), CALENDAR)
def test_a_calendar_record_weights_samples_by_their_days(stamps, covered, expected):
    values = np.arange(len(stamps), dtype=float) ** 2 + 1
    assert hmp_time.covers(MONTHLY_AXIS, stamps) is covered
    np.testing.assert_allclose(
        hmp_time.mean_on_periods(MONTHLY_AXIS, stamps, values), expected, rtol=1e-15
    )


def test_mean_keeps_trailing_axes():
    stamps = pd.date_range("2001-01-01", periods=12, freq="MS")
    values = np.arange(24.0).reshape(12, 2)
    out = hmp_time.mean_on_periods(MONTHLY_AXIS, stamps, values)
    assert out.shape == (4, 2)
    np.testing.assert_allclose(
        out, [[2, 3], [8, 9], [13.978260869565217, 14.978260869565217], [20, 21]], rtol=1e-15
    )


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
