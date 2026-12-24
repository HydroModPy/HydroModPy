"""Units: every spelling converts to SI, a rate times a time is a length, conversion is linear.

The model works in SI: a bare number is SI, a text with a unit is converted once. The
hand-computed rows pin conversions to their definition, the property tests draw a number
and a unit of the table and check the linearity laws (conversion adds and scales), and the
rows hold the spellings, the parse and the refusals.
"""

from __future__ import annotations

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st

from hydromodpy import units

DAY = 86400.0  # seconds in a day
NUM = st.floats(min_value=-1e6, max_value=1e6, allow_nan=False, allow_infinity=False)
UNIT_TEXTS = st.sampled_from(list(units.UNITS))


def test_mm_per_day_reads_as_metres_per_second():
    # 1 mm = 1e-3 m and 1 day = 86400 s, so 1 mm/day is 1e-3/86400 m/s.
    assert units.to_si(1.0, "mm/day") == 1.0e-3 / DAY
    assert units.to_si(DAY, "mm/day") == 1.0e-3  # one day of 1 mm/day is 1 mm of water


# A year is 365.25 days, 31 557 600 s; a month is a twelfth of it, 2 629 800 s; a week is
# 604 800 s. Each factor is written by hand from these and from the metric prefixes.
@pytest.mark.parametrize(
    ("unit", "si"),
    [
        ("mm/year", 1.0e-3 / 31_557_600.0),
        ("mm/yr", 1.0e-3 / 31_557_600.0),
        ("mm/y", 1.0e-3 / 31_557_600.0),
        ("mm/month", 1.0e-3 / 2_629_800.0),
        ("mm/week", 1.0e-3 / 604_800.0),
        ("l/s", 0.001),
        ("cm/s", 0.01),
        ("m3/h", 1.0 / 3600.0),
        ("ha", 10_000.0),
        ("km2", 1_000_000.0),
    ],
)
def test_one_of_a_unit_in_si(unit, si):
    assert units.to_si(1.0, unit) == pytest.approx(si, rel=1e-12)


@given(rate=st.floats(0.0, 1e3, allow_nan=False), seconds=st.floats(0.0, 1e8, allow_nan=False))
def test_a_rate_in_mm_per_day_times_seconds_gives_metres(rate, seconds):
    depth_m = units.to_si(rate, "mm/day") * seconds
    assert depth_m == pytest.approx(units.to_si(rate * seconds / DAY, "mm"), rel=1e-12)


@given(a=NUM, b=NUM, text=UNIT_TEXTS)
def test_the_conversion_adds(a, b, text):
    expected = units.to_si(a, text) + units.to_si(b, text)
    assert units.to_si(a + b, text) == pytest.approx(expected, rel=1e-9, abs=1e-9)


@given(value=NUM, factor=st.floats(-1e3, 1e3, allow_nan=False), text=UNIT_TEXTS)
def test_the_conversion_scales(value, factor, text):
    assert units.to_si(factor * value, text) == pytest.approx(
        factor * units.to_si(value, text), rel=1e-9, abs=1e-9
    )


@pytest.mark.parametrize("unit", [None, "", "  "])
def test_a_bare_number_is_already_si(unit):
    assert units.to_si(3, unit) == 3.0
    assert units.to_si(3, unit, "velocity") == 3.0


@pytest.mark.parametrize(
    ("unit", "same"),
    [
        ("m.d-1", "m/d"),
        ("mm day-1", "mm/day"),
        ("mm.d**-1", "mm/d"),
        ("m·s⁻¹", "m/s"),
        ("m³·day⁻¹", "m3/day"),
        ("L min^-1", "l/min"),
        ("m2 d-1", "m2/d"),
        ("MJ m-2 d-1", "mj/m2/d"),
        ("W.m⁻²", "w/m2"),
        ("m−1", "1/m"),
    ],
)
def test_a_negative_power_is_a_division(unit, same):
    kind = units.kind_of(same)
    assert units.to_si(1.0, unit, kind) == units.to_si(1.0, same, kind)


@pytest.mark.parametrize("unit", ["m-d-1", "mm d-2", "m d -1 s", "md-1"])
def test_a_power_that_is_no_unit_stays_refused(unit):
    with pytest.raises(ValueError, match="unknown"):
        units.kind_of(unit)


@pytest.mark.parametrize("unit", ["M/S", " m / s ", "m*s^-1", "m.s-1", "M/Day"])
def test_a_spelling_reads_as_its_unit(unit):
    assert units.kind_of(unit) == "velocity"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("0.8 mm/day", (0.8, "mm/day")),
        ("1e-4 m/s", (1e-4, "m/s")),
        ("  -2.5km ", (-2.5, "km")),
        ("12", (12.0, "")),
    ],
)
def test_parse_splits_a_number_and_its_unit(text, expected):
    assert units.parse(text) == expected


@pytest.mark.parametrize("text", ["mm/day", "", 4])
def test_parse_refuses_a_text_without_a_leading_number(text):
    with pytest.raises(ValueError, match="not a number"):
        units.parse(text)


@pytest.mark.parametrize(
    ("value", "kind", "expected"),
    [
        ("0.8 mm/day", "velocity", units.to_si(0.8, "mm/day")),
        ("10 l/s", "discharge", 0.01),
        (1e-4, "velocity", 1e-4),
    ],
)
def test_read_si_takes_a_number_or_a_text(value, kind, expected):
    assert units.read_si(value, kind) == pytest.approx(expected, rel=1e-12)


@pytest.mark.parametrize("value", [5, "5", "5 d", "120 h", "432000 s"])
def test_a_duration_in_days_reads_a_bare_number_as_days(value):
    assert units.as_days(value) == pytest.approx(5.0, rel=1e-12)


@pytest.mark.parametrize(
    ("value", "unit", "kind", "match"),
    [
        (1.0, "furlong", None, "unknown unit 'furlong'"),
        (1.0, "furlong", "length", "accepted for length: .*km"),
        (1.0, "mm/day", "length", "a velocity unit, not length"),
        (1.0, "m", "weight", "unknown kind 'weight'"),
        (True, "m", None, "not a quantity"),
    ],
)
def test_a_bad_unit_or_kind_is_refused(value, unit, kind, match):
    with pytest.raises(ValueError, match=match):
        units.to_si(value, unit, kind)


def test_an_array_converts_without_touching_the_input():
    values = np.array([1.0, 2.0])
    out = units.to_si(values, "mm/day")
    np.testing.assert_array_equal(out, np.array([1.0, 2.0]) * (1.0e-3 / DAY))
    np.testing.assert_array_equal(values, [1.0, 2.0])


def test_the_module_does_not_import_pint():
    source = units.__loader__.get_source(units.__name__)
    assert "pint" not in source
