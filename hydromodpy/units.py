"""Units: one table, text to (kind, factor to SI), and the functions that read it.

The model works in SI: the internal unit of every quantity is its SI unit, listed per
kind in `SI_SPELLING` below (m, s, m2, m3, m/s, m3/s, m2/s, 1/m, 1/s, W/m2, 1). A bare
number in the TOML is SI. A string with a unit (``"0.8 mm/day"``) is converted here,
once, when the config is read.

A unit text is matched after it is lower-cased and stripped of spaces, ``^``, ``*``
and ``.``, so ``"m^2/s"``, ``"M2/S"`` and ``"m2 / s"`` are one spelling. A negative
power is a division, so ``"mm d-1"``, ``"mm.d-1"`` and ``"mm·d⁻¹"`` read as ``"mm/d"``.
A year is 365.25 days and a month is a twelfth of it.
"""

from __future__ import annotations

import re
from typing import Annotated

import numpy as np
from pydantic import BeforeValidator

# %% constants
_MIN, _H, _DAY, _WEEK = 60.0, 3600.0, 86400.0, 604800.0
_YEAR = 365.25 * _DAY
_MONTH = _YEAR / 12.0

_NUMBER = re.compile(r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(.*?)\s*$")
_SUPERSCRIPT = str.maketrans({"¹": "1", "²": "2", "³": "3", "⁻": "-", "−": "-", "·": ".", "⋅": "."})
_NEGATIVE_POWER = re.compile(r"(?:^|[\s.*]+)([a-z]+)\s*(?:\^|\*\*)?\s*-(\d)")


# %% reading a unit
def _spelling(unit: str) -> str:
    """Return the table key a unit text reads as.

    Parameters
    ----------
    unit : str
        Unit text, such as "m^2/s".

    Returns
    -------
    str
        Lower-case text without spaces, `^`, `*` and `.`, a negative power written as a division.
    """
    written = unit.strip().lower().translate(_SUPERSCRIPT)
    text = _packed(written)
    if text in UNITS or "-" not in text:
        return text
    divided = _NEGATIVE_POWER.sub(
        lambda found: f"/{found[1]}{found[2] if found[2] != '1' else ''}", written
    )
    return _packed(f"1{divided}" if divided.startswith("/") else divided)


def _packed(text: str) -> str:
    """Drop the signs that do not change what a unit text means.

    Parameters
    ----------
    text : str
        Lower-case unit text.

    Returns
    -------
    str
        Text without spaces, `^`, `*` and `.`.
    """
    return re.sub(r"[\s^*.]", "", text)


def _kind_units(kind: str) -> str:
    """List the accepted unit texts of a kind.

    Parameters
    ----------
    kind : str
        Kind of quantity, such as `length`.

    Returns
    -------
    str
        Sorted units separated by commas.
    """
    return ", ".join(sorted(text for text, (k, _) in UNITS.items() if k == kind))


def kind_of(unit: str) -> str:
    """Return the kind a unit text measures, or refuse an unknown unit.

    Parameters
    ----------
    unit : str
        Unit text.

    Returns
    -------
    str
        Kind of quantity it measures.

    Raises
    ------
    ValueError
        When the unit is unknown.
    """
    row = UNITS.get(_spelling(unit))
    if row is None:
        kinds = ", ".join(sorted({k for k, _ in UNITS.values()}))
        raise ValueError(f"unknown unit {unit!r}; the kinds read are: {kinds}")
    return row[0]


# %% converting
def to_si(
    value: float | np.ndarray, unit: str | None, kind: str | None = None
) -> float | np.ndarray:
    """Return ``value`` written in ``unit`` as SI.

    A bare number (``unit`` None or empty) is already SI. A ``kind`` makes the call refuse
    a unit that measures something else, and the error lists the units that kind accepts.

    Parameters
    ----------
    value : float | np.ndarray
        Number or array written in `unit`.
    unit : str | None
        Unit text, None or empty when the value is already SI.
    kind : str | None, optional
        Kind the unit must measure, None to accept any.

    Returns
    -------
    float | np.ndarray
        The value in the SI unit of its kind.

    Raises
    ------
    ValueError
        When the value is not a quantity, or the unit or the kind is unknown or they do not match.
    """
    if isinstance(value, bool | list | dict):
        raise ValueError(f"{value!r} is not a quantity, write one number or one text with its unit")
    known = {k for k, _ in UNITS.values()}
    if kind is not None and kind not in known:
        raise ValueError(f"unknown kind {kind!r}; the kinds are: {', '.join(sorted(known))}")
    if unit is None or not unit.strip():
        return value if isinstance(value, np.ndarray) else float(value)
    row = UNITS.get(_spelling(unit))
    if row is None or (kind is not None and row[0] != kind):
        if kind is None:
            return kind_of(unit)  # raises the unknown-unit refusal
        why = "unknown" if row is None else f"a {row[0]} unit, not {kind}"
        raise ValueError(f"unit {unit!r} is {why}; accepted for {kind}: {_kind_units(kind)}")
    factor = row[1]
    if isinstance(value, np.ndarray):
        return value.astype(float) * factor
    return float(value) * factor


def parse(text: str) -> tuple[float, str]:
    """Split ``"0.8 mm/day"`` into ``(0.8, "mm/day")``. A bare number gives an empty unit.

    Parameters
    ----------
    text : str
        Number with an optional unit, such as "0.8 mm/day".

    Returns
    -------
    number : float
        The number.
    unit : str
        The unit text, empty for a bare number.

    Raises
    ------
    ValueError
        When the text is not of this form.
    """
    match = _NUMBER.match(text) if isinstance(text, str) else None
    if match is None:
        raise ValueError(f"{text!r} is not a number with an optional unit, like '0.8 mm/day'")
    return float(match.group(1)), match.group(2)


def read_si(value: float | str, kind: str) -> float:
    """Return a number or a ``"<number> <unit>"`` text as SI of ``kind``.

    Parameters
    ----------
    value : float | str
        Number in SI, or text with its unit.
    kind : str
        Kind of quantity expected, such as `length`.

    Returns
    -------
    float
        Value in the SI unit of the kind.
    """
    if isinstance(value, str):
        number, unit = parse(value)
        return float(to_si(number, unit, kind))
    return float(to_si(value, None, kind))


# %% quantities of an option
def as_length(value: float | str) -> float:
    """A length in metres from a number or a text such as "50 m" or "0.05 km".

    Parameters
    ----------
    value : float | str
        Number in m, or text with a length unit.

    Returns
    -------
    float
        Length in m.
    """
    return read_si(value, "length")


Length = Annotated[float, BeforeValidator(as_length, json_schema_input_type=float | str)]
"""A length field of an options class: a number in metres or a text with its unit."""


def as_rate(value: float | str) -> float:
    """A rate of water per area in m/s from a text such as "0.8 mm/day". A bare number is refused.

    Nobody thinks of rain or recharge in m/s, so a bare 0.8 is always meant in another unit.

    Parameters
    ----------
    value : float | str
        Text with its unit, such as "0.8 mm/day", or 0.

    Returns
    -------
    float
        Rate in m/s.

    Raises
    ------
    ValueError
        When a number other than 0 has no unit.
    """
    number, unit = parse(value) if isinstance(value, str) else (value, "")
    if number != 0 and not unit:
        raise ValueError(f'write the unit, for example "{value} mm/day"')
    return read_si(value, "velocity")


Rate = Annotated[float, BeforeValidator(as_rate, json_schema_input_type=float | str)]
"""A rain, recharge or evaporation field of an options class: a text with its unit, or 0."""


def as_days(value: float | str) -> float:
    """A duration in days from a number of days or a text such as "6 months" or "100 years".

    Parameters
    ----------
    value : float | str
        Number of days, or text with a time unit.

    Returns
    -------
    float
        Duration in days.
    """
    number, unit = parse(value) if isinstance(value, str) else (float(value), "")
    return float(to_si(number, unit, "time")) / _DAY if unit.strip() else number


Days = Annotated[float, BeforeValidator(as_days, json_schema_input_type=float | str)]
"""A long duration of an options class (a residence time): a number of days or a text."""


# text -> (kind, factor to SI). SI units: m, s, m2, m3, m/s, m3/s, m2/s, 1/m, 1/s, W/m2.
SI_SPELLING = {
    "length": "m",
    "time": "s",
    "area": "m2",
    "volume": "m3",
    "velocity": "m s-1",
    "discharge": "m3 s-1",
    "diffusivity": "m2 s-1",
    "inverse_length": "m-1",
    "inverse_time": "s-1",
    "radiation": "W m-2",
    "fraction": "1",
}
"""The udunits spelling of the SI unit of each kind, as the tables write it."""


# %% registry
UNITS: dict[str, tuple[str, float]] = {
    "m": ("length", 1.0),
    "meter": ("length", 1.0),
    "meters": ("length", 1.0),
    "metre": ("length", 1.0),
    "metres": ("length", 1.0),
    "km": ("length", 1000.0),
    "cm": ("length", 1.0e-2),
    "mm": ("length", 1.0e-3),
    "s": ("time", 1.0),
    "sec": ("time", 1.0),
    "second": ("time", 1.0),
    "seconds": ("time", 1.0),
    "min": ("time", _MIN),
    "minute": ("time", _MIN),
    "minutes": ("time", _MIN),
    "h": ("time", _H),
    "hr": ("time", _H),
    "hour": ("time", _H),
    "hours": ("time", _H),
    "d": ("time", _DAY),
    "day": ("time", _DAY),
    "days": ("time", _DAY),
    "week": ("time", _WEEK),
    "weeks": ("time", _WEEK),
    "month": ("time", _MONTH),
    "months": ("time", _MONTH),
    "y": ("time", _YEAR),
    "yr": ("time", _YEAR),
    "year": ("time", _YEAR),
    "years": ("time", _YEAR),
    "m2": ("area", 1.0),
    "cm2": ("area", 1.0e-4),
    "mm2": ("area", 1.0e-6),
    "km2": ("area", 1.0e6),
    "ha": ("area", 1.0e4),
    "hectare": ("area", 1.0e4),
    "hectares": ("area", 1.0e4),
    "m3": ("volume", 1.0),
    "l": ("volume", 1.0e-3),
    "liter": ("volume", 1.0e-3),
    "liters": ("volume", 1.0e-3),
    "m/s": ("velocity", 1.0),
    "ms-1": ("velocity", 1.0),
    "m/d": ("velocity", 1.0 / _DAY),
    "m/day": ("velocity", 1.0 / _DAY),
    "m/h": ("velocity", 1.0 / _H),
    "m/hr": ("velocity", 1.0 / _H),
    "m/month": ("velocity", 1.0 / _MONTH),
    "m/y": ("velocity", 1.0 / _YEAR),
    "m/yr": ("velocity", 1.0 / _YEAR),
    "m/year": ("velocity", 1.0 / _YEAR),
    "cm/s": ("velocity", 1.0e-2),
    "cms-1": ("velocity", 1.0e-2),
    "cm/d": ("velocity", 1.0e-2 / _DAY),
    "cm/day": ("velocity", 1.0e-2 / _DAY),
    "cm/h": ("velocity", 1.0e-2 / _H),
    "cm/hr": ("velocity", 1.0e-2 / _H),
    "mm/s": ("velocity", 1.0e-3),
    "mms-1": ("velocity", 1.0e-3),
    "mm/min": ("velocity", 1.0e-3 / _MIN),
    "mm/h": ("velocity", 1.0e-3 / _H),
    "mm/hr": ("velocity", 1.0e-3 / _H),
    "mm/hour": ("velocity", 1.0e-3 / _H),
    "mm/d": ("velocity", 1.0e-3 / _DAY),
    "mm/day": ("velocity", 1.0e-3 / _DAY),
    "mm/week": ("velocity", 1.0e-3 / _WEEK),
    "mm/month": ("velocity", 1.0e-3 / _MONTH),
    "mm/y": ("velocity", 1.0e-3 / _YEAR),
    "mm/yr": ("velocity", 1.0e-3 / _YEAR),
    "mm/year": ("velocity", 1.0e-3 / _YEAR),
    "m3/s": ("discharge", 1.0),
    "m3s-1": ("discharge", 1.0),
    "m3/min": ("discharge", 1.0 / _MIN),
    "m3/h": ("discharge", 1.0 / _H),
    "m3/hr": ("discharge", 1.0 / _H),
    "m3/d": ("discharge", 1.0 / _DAY),
    "m3/day": ("discharge", 1.0 / _DAY),
    "m3/month": ("discharge", 1.0 / _MONTH),
    "m3/y": ("discharge", 1.0 / _YEAR),
    "m3/yr": ("discharge", 1.0 / _YEAR),
    "m3/year": ("discharge", 1.0 / _YEAR),
    "l/s": ("discharge", 1.0e-3),
    "l/min": ("discharge", 1.0e-3 / _MIN),
    "l/h": ("discharge", 1.0e-3 / _H),
    "l/hr": ("discharge", 1.0e-3 / _H),
    "l/d": ("discharge", 1.0e-3 / _DAY),
    "l/day": ("discharge", 1.0e-3 / _DAY),
    "m2/s": ("diffusivity", 1.0),
    "m2s-1": ("diffusivity", 1.0),
    "m2/h": ("diffusivity", 1.0 / _H),
    "m2/hr": ("diffusivity", 1.0 / _H),
    "m2/d": ("diffusivity", 1.0 / _DAY),
    "m2/day": ("diffusivity", 1.0 / _DAY),
    "cm2/s": ("diffusivity", 1.0e-4),
    "cm2/h": ("diffusivity", 1.0e-4 / _H),
    "cm2/d": ("diffusivity", 1.0e-4 / _DAY),
    "cm2/day": ("diffusivity", 1.0e-4 / _DAY),
    "mm2/s": ("diffusivity", 1.0e-6),
    "mm2/h": ("diffusivity", 1.0e-6 / _H),
    "mm2/d": ("diffusivity", 1.0e-6 / _DAY),
    "mm2/day": ("diffusivity", 1.0e-6 / _DAY),
    "1/m": ("inverse_length", 1.0),
    "m-1": ("inverse_length", 1.0),
    "1/cm": ("inverse_length", 1.0e2),
    "cm-1": ("inverse_length", 1.0e2),
    "1/km": ("inverse_length", 1.0e-3),
    "1/s": ("inverse_time", 1.0),
    "s-1": ("inverse_time", 1.0),
    "1/sec": ("inverse_time", 1.0),
    "1/min": ("inverse_time", 1.0 / _MIN),
    "min-1": ("inverse_time", 1.0 / _MIN),
    "1/h": ("inverse_time", 1.0 / _H),
    "1/hr": ("inverse_time", 1.0 / _H),
    "h-1": ("inverse_time", 1.0 / _H),
    "1/d": ("inverse_time", 1.0 / _DAY),
    "1/day": ("inverse_time", 1.0 / _DAY),
    "d-1": ("inverse_time", 1.0 / _DAY),
    "day-1": ("inverse_time", 1.0 / _DAY),
    "w/m2": ("radiation", 1.0),
    "wm-2": ("radiation", 1.0),
    "j/m2/s": ("radiation", 1.0),
    "mj/m2/d": ("radiation", 1.0e6 / _DAY),
    "mj/m2/day": ("radiation", 1.0e6 / _DAY),
    "mjm-2d-1": ("radiation", 1.0e6 / _DAY),
    "mjm-2day-1": ("radiation", 1.0e6 / _DAY),
    "kwh/m2/d": ("radiation", 3.6e6 / _DAY),
    "kwh/m2/day": ("radiation", 3.6e6 / _DAY),
    "j/cm2/d": ("radiation", 1.0e4 / _DAY),
    "j/cm2/day": ("radiation", 1.0e4 / _DAY),
    "cal/cm2/d": ("radiation", 4.184e4 / _DAY),
    "cal/cm2/day": ("radiation", 4.184e4 / _DAY),
    "langley/day": ("radiation", 4.184e4 / _DAY),
    "-": ("fraction", 1.0),
    "1": ("fraction", 1.0),
    "dimensionless": ("fraction", 1.0),
    "%": ("fraction", 1.0e-2),
    "percent": ("fraction", 1.0e-2),
}
