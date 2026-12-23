"""How a variable of a run is shown: its unit on a figure, its colours, its scale, its label.

A run stores SI units. A reader wants a recharge in mm/day and a concentration in mg/L, so each
physical quantity has one row in `SHOWN`, and each field or series names its quantity in `fields.py`.
Every number a figure takes or draws, `limits` included, is in the unit shown beside it.

A flow per cell (m3/s) depends on the size of the cell, so a map shows it over the area of the cell.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Literal

import numpy as np
from matplotlib import colormaps
from matplotlib.colors import Colormap, LinearSegmentedColormap, LogNorm, Normalize, TwoSlopeNorm
from pydantic import AfterValidator

from hydromodpy.errors import DisplayError, nearest
from hydromodpy.fields import FIELDS, SERIES
from hydromodpy.figure_style import Ramps

MM_PER_DAY = 86_400_000.0  # m/s to mm/day
GRAMS_PER_DAY = 86_400_000.0  # kg/s to g/day


@dataclass(frozen=True)
class Shown:
    """How the values of a quantity are drawn.

    Parameters
    ----------
    unit : str, optional
        Unit as matplotlib writes it, empty for a number without unit.
    factor : float, optional
        Multiplier from SI to `unit`.
    colours : str, optional
        Colour map of matplotlib, or one of `figure_style.Ramps`.
    log : bool, optional
        True for a logarithmic colour scale.
    signed : bool, optional
        True when both signs mean something, so zero is in the middle of the colours.
    per_area : bool, optional
        True for a flow per cell, drawn over the area of the cell.
    layers : Literal['top', 'sum'], optional
        One value per column, the first active layer with "top" or the sum with "sum".
    label : str, optional
        Name written on the figure.
    classes : tuple[tuple[int, str], ...], optional
        Values of a category and their names.
    """

    unit: str = ""  # as matplotlib writes it, empty for a number without unit
    factor: float = 1.0  # SI to `unit`
    colours: str = "viridis"  # a colour map of matplotlib, or one of `figure_style.Ramps`
    log: bool = False
    signed: bool = False  # both signs mean something, so zero is in the middle of the colours
    per_area: bool = False  # a flow per cell, drawn over the area of the cell
    layers: Literal["top", "sum"] = (
        "top"  # one value per column: the first active layer, or the sum
    )
    label: str = ""
    classes: tuple[tuple[int, str], ...] = ()  # the values of a category and their names

    @property
    def title(self) -> str:
        """The label with its unit."""
        return f"{self.label} ({self.unit})" if self.unit else self.label


SHOWN = {
    "head": Shown("m", colours="water_level"),
    "elevation": Shown("m", colours="relief"),
    "depth": Shown("m", colours="water_depth"),
    "thickness": Shown("m", colours="cividis", layers="sum"),
    "velocity": Shown("mm day$^{-1}$", MM_PER_DAY, "RdBu_r", signed=True),
    "rate": Shown("mm day$^{-1}$", MM_PER_DAY, "YlGnBu"),
    "cell_flow": Shown(
        "mm day$^{-1}$", MM_PER_DAY, "RdBu", signed=True, per_area=True, layers="sum"
    ),
    "flow": Shown("m$^3$ s$^{-1}$", colours="YlGnBu"),
    "conductivity": Shown("m s$^{-1}$", colours="cividis", log=True),
    "specific_storage": Shown("m$^{-1}$", colours="cividis", log=True),
    "fraction": Shown("", colours="cividis"),
    "concentration": Shown("mg L$^{-1}$", 1000.0, "magma_r"),
    "mass_flux": Shown("g day$^{-1}$", GRAMS_PER_DAY, "magma_r", layers="sum"),
    "mass": Shown("kg", colours="magma_r", layers="sum"),
    "azimuth": Shown("°", colours="twilight", signed=True),
    "angle": Shown("°", colours="RdBu_r", signed=True),
    "area": Shown("m$^2$"),
    "volume": Shown("m$^3$"),
    "category": Shown(),
    "index": Shown(),
    # quantities a figure computes, which no run stores
    "duration": Shown("years", 1 / (365.25 * 86_400.0), "water_age", log=True),
    "distance": Shown("m", colours="water_age", log=True),
}
"""One row per `quantity` of `fields.py`."""


def colour_map(name: str, ramps: Ramps = Ramps()) -> Colormap:
    """The colour map of a name of `ramps` or of matplotlib.

    Parameters
    ----------
    name : str
        Name of a colour map of `ramps` or of matplotlib.
    ramps : Ramps, optional
        Colour ramps of the style.

    Returns
    -------
    Colormap
        Colour map.
    """
    if name not in Ramps.model_fields:
        return colormaps[name]
    base, low, high, white = getattr(ramps, name)
    colours = colormaps[base](np.linspace(low, high, 256))
    colours[:, :3] += (1 - colours[:, :3]) * white
    return LinearSegmentedColormap.from_list(name, colours)


def written_unit(unit: str) -> str:
    """A unit as matplotlib writes it: `m3/s` reads m$^3$ s$^{-1}$, and `-` is no unit.

    Parameters
    ----------
    unit : str
        Unit such as `m3/s`, `-` for none.

    Returns
    -------
    str
        Same unit as matplotlib writes it, with powers as superscripts.
    """
    above, _, below = unit.partition("/")
    # a number is a power, and in a formula between brackets, mg(NO3), it counts atoms
    above = re.sub(
        r"\(.*?\)|\d+",
        lambda m: re.sub(r"(\d+)", r"$_\1$", m[0]) if m[0][0] == "(" else f"$^{m[0]}$",
        above,
    )
    parts = [above] if above not in ("", "-", "1") else []
    if below:
        name, power = re.fullmatch(r"(.*?)(\d*)", below).groups()
        parts.append(f"{name}$^{{-{power or 1}}}$")
    return " ".join(parts)


def shown(variable: str) -> Shown:
    """How a field or a series is drawn, by its name in `FIELDS` or `SERIES`.

    Parameters
    ----------
    variable : str
        Name of a field in FIELDS or of a series in SERIES.

    Returns
    -------
    Shown
        How the variable is drawn, with its own label and classes.

    Raises
    ------
    DisplayError
        When no field and no series has this name.
    """
    row = FIELDS.get(variable) or SERIES.get(variable)
    if row is None:
        raise DisplayError(
            f"no variable {variable!r}{nearest(variable, [*FIELDS, *SERIES])}", code="E701"
        )
    how = replace(SHOWN[row.quantity], label=row.label, classes=row.classes)
    if row.sign in ("positive", "negative") and how.signed:
        # a term that has one sign has no middle: the drains are drawn from white to dark
        colours = "YlGnBu" if row.sign == "positive" else "YlOrRd_r"
        how = replace(how, signed=False, colours=colours)
    return how if row.log is None else replace(how, log=row.log)


def _known(variable: str | None) -> str | None:
    """Refuse a variable that names no field and no series.

    Parameters
    ----------
    variable : str | None
        Name given by an option, None when unset.

    Returns
    -------
    str | None
        Same name.
    """
    if variable is not None:
        shown(variable)
    return variable


KNOWN = AfterValidator(_known)
"""The check of an option that names a variable: a project with a wrong name stops before the solve."""


def norm_of(
    values: np.ndarray, how: Shown, limits: tuple[float, float] | None, log: bool
) -> tuple[Normalize, str]:
    """The scale of the colours, and which end of the bar holds values beyond `limits`.

    Without `limits` the scale goes from the smallest to the largest value. A log scale leaves out
    what is not positive. A signed quantity has zero in the middle of the colours.

    Parameters
    ----------
    values : np.ndarray
        Values to colour, in the shown unit.
    how : Shown
        How the quantity is drawn.
    limits : tuple[float, float] | None
        Ends of the colour scale in the shown unit, None for the smallest and largest value.
    log : bool
        True for a logarithmic scale, which leaves out what is not positive.

    Returns
    -------
    norm : Normalize
        Scale of the colours.
    extend : str
        "both", "min", "max" or "neither", the ends of the bar that hold values beyond `limits`.

    Raises
    ------
    DisplayError
        When no value can be drawn, or a log scale starts at or below zero.
    """
    held = values[np.isfinite(values)]
    if log:
        held = held[held > 0]
    if not held.size:
        raise DisplayError(
            f"{how.label} has no {'positive ' if log else ''}value to draw", code="E700"
        )
    low, high = limits or (float(held.min()), float(held.max()))
    if log and low <= 0:
        raise DisplayError(f"a log scale starts above zero, limits says {low:g}", code="E700")
    under, over = held.min() < low, held.max() > high
    extend = {(True, True): "both", (True, False): "min", (False, True): "max"}.get(
        (bool(under), bool(over)), "neither"
    )
    if low == high:  # one value everywhere: a scale around it
        low, high = (low / 2, high * 2) if log else (low - 0.5, high + 0.5)
    if log:
        return LogNorm(low, high), extend
    if how.signed and limits is None:
        far = max(abs(low), abs(high))
        return TwoSlopeNorm(0.0, -far, far), extend
    return Normalize(low, high), extend
