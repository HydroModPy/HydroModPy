"""K01, K02: the unit table agrees with the v2 factors to the bit, and refuses what it does not know."""

import numpy as np
import pytest

from hydromodpy import units

# (value, unit, kind, SI value). Values come from the v2 hydromodpy.core.units
# convert_to_si (quantities.py table) and parse_to_canonical_magnitude (pint).
ROWS = [
    (2.5, "m", "length", 2.5),
    (2.5, "km", "length", 2500.0),
    (7.0, "cm", "length", 0.07),
    (120.0, "mm", "length", 0.12),
    (1.5, "min", "time", 90.0),
    (2.0, "h", "time", 7200.0),
    (3.0, "day", "time", 259200.0),
    (0.5, "year", "time", 15778800.0),
    (10.0, "s", "time", 10.0),
    (1e-4, "m/s", "velocity", 0.0001),
    (8.64, "m/day", "velocity", 0.0001),
    (0.36, "m/h", "velocity", 9.999999999999999e-05),
    (5e-3, "cm/s", "velocity", 5e-05),
    (0.8, "mm/day", "velocity", 9.259259259259259e-09),
    (2.0, "mm/d", "velocity", 2.3148148148148148e-08),
    (40.0, "cm/day", "velocity", 4.6296296296296296e-06),
    (500.0, "mm/yr", "velocity", 1.5844043907014474e-08),
    (500.0, "mm/year", "velocity", 1.5844043907014474e-08),
    (30.0, "mm/month", "velocity", 1.1407711613050423e-08),
    (2.0, "m/year", "velocity", 6.33761756280579e-08),
    (1.0, "m2/s", "diffusivity", 1.0),
    (86.4, "m2/day", "diffusivity", 0.001),
    (3.0, "cm2/s", "diffusivity", 0.00030000000000000003),
    (2.0, "m3/s", "discharge", 2.0),
    (10.0, "l/s", "discharge", 0.01),
    (100.0, "m3/day", "discharge", 0.0011574074074074073),
    (36.0, "m3/h", "discharge", 0.01),
    (120.0, "m3/min", "discharge", 2.0),
    (1.0, "m3 s-1", "discharge", 1.0),
    (1.0, "1/day", "inverse_time", 1.1574074074074073e-05),
    (2.0, "1/h", "inverse_time", 0.0005555555555555556),
    (3.0, "1/s", "inverse_time", 3.0),
    (1e-7, "1/km", "inverse_length", 1e-10),
    (1.0, "MJ/m2/day", "radiation", 11.574074074074074),
    (100.0, "W/m2", "radiation", 100.0),
    (2.0, "kWh/m2/day", "radiation", 83.33333333333333),
    (3.0, "km2", "area", 3.0e6),
    (2.0, "ha", "area", 2.0e4),
    (2.0, "m2", "area", 2.0),
    (5.0, "l", "volume", 5.0e-3),
    (25.0, "%", "fraction", 0.25),
    (0.2, "-", "fraction", 0.2),
]


@pytest.mark.parametrize(("value", "unit", "kind", "expected"), ROWS)
def test_to_si_matches_the_v2_to_the_bit(value, unit, kind, expected):
    assert units.to_si(value, unit, kind) == expected
    assert units.to_si(value, unit) == expected
    assert units.kind_of(unit) == kind


@pytest.mark.parametrize("unit", ["M/S", " m / s ", "m*s^-1", "m.s-1", "M/Day"])
def test_a_spelling_reads_as_its_unit(unit):
    assert units.kind_of(unit) == "velocity"


@pytest.mark.parametrize("unit", [None, "", "  "])
def test_a_bare_number_is_si(unit):
    assert units.to_si(3, unit) == 3.0
    assert units.to_si(3, unit, "velocity") == 3.0


def test_an_array_converts_without_touching_the_input():
    values = np.array([1.0, 2.0])
    out = units.to_si(values, "mm/day")
    np.testing.assert_array_equal(out, np.array([1.0, 2.0]) * (1.0e-3 / 86400.0))
    np.testing.assert_array_equal(values, [1.0, 2.0])


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("0.8 mm/day", (0.8, "mm/day")),
        ("1e-4 m/s", (1e-4, "m/s")),
        ("  -2.5km ", (-2.5, "km")),
        ("12", (12.0, "")),
        (".5 m3/s", (0.5, "m3/s")),
    ],
)
def test_parse_splits_number_and_unit(text, expected):
    assert units.parse(text) == expected


@pytest.mark.parametrize("text", ["mm/day", "", 4])
def test_parse_refuses_a_text_without_a_leading_number(text):
    with pytest.raises(ValueError, match="not a number"):
        units.parse(text)


@pytest.mark.parametrize(
    ("value", "unit", "kind", "match"),
    [
        (1.0, "furlong", None, "unknown unit 'furlong'"),
        (1.0, "furlong", "length", "accepted for length: .*km"),
        (1.0, "mm/day", "length", "a velocity unit, not length"),
        (1.0, "m", "velocity", "accepted for velocity: .*mm/day"),
        (1.0, "m", "weight", "unknown kind 'weight'"),
        (True, "m", None, "boolean"),
    ],
)
def test_refusals_name_what_is_accepted(value, unit, kind, match):
    with pytest.raises(ValueError, match=match):
        units.to_si(value, unit, kind)


@pytest.mark.parametrize(
    ("value", "kind", "expected"),
    [
        ("0.8 mm/day", "velocity", 9.259259259259259e-09),
        (1e-4, "velocity", 1e-4),
        ("500 mm/yr", "velocity", 1.5844043907014474e-08),
        ("10 l/s", "discharge", 0.01),
    ],
)
def test_read_si_takes_a_number_or_a_text(value, kind, expected):
    assert units.read_si(value, kind) == expected


def test_the_module_does_not_import_pint():
    source = units.__loader__.get_source(units.__name__)
    assert "pint" not in source
