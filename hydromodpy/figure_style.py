"""The look of the figures as keys: `[figures.style]` and `[figures.site]`.

The sizes, the colours and the colour maps shared by every figure, and what the figures of a site
shows. `figures/theme.py` draws with them. They stand here, away from the functions that draw, so a
project is read without loading matplotlib.
"""

from __future__ import annotations

import re
from typing import Annotated, Any

from pydantic import AfterValidator, Field

from hydromodpy.options import Numbers, dev, expert


# %% colours and colour maps
def _colour(text: str) -> str:
    """Refuse a text that is not a colour.

    Parameters
    ----------
    text : str
        Colour as `#RRGGBB` or a CSS4 name of matplotlib.

    Returns
    -------
    str
        The same text.

    Raises
    ------
    ValueError
        When the text is neither form.
    """
    if re.fullmatch(r"#[0-9A-Fa-f]{6}", text):
        return text
    from matplotlib.colors import CSS4_COLORS

    if text.lower() not in CSS4_COLORS:
        raise ValueError(f'{text!r} is not a colour, write "#4477AA" or a name such as "black"')
    return text


def _colour_map_name(text: str) -> str:
    """Refuse a name that is no colour map of matplotlib.

    Parameters
    ----------
    text : str
        Name of a colour map, such as "viridis".

    Returns
    -------
    str
        The same text.

    Raises
    ------
    ValueError
        When matplotlib has no colour map of this name.
    """
    from matplotlib import colormaps

    if text not in colormaps:
        raise ValueError(f'{text!r} is no colour map of matplotlib, write one such as "viridis"')
    return text


Colour = Annotated[str, AfterValidator(_colour)]
"""A colour as matplotlib and a web page both read it: `"#4477AA"` or a name such as `"black"`."""
Share = Annotated[float, Field(ge=0.0, le=1.0)]
Percent = Annotated[float, Field(ge=0.0, le=100.0)]
Ramp = tuple[Annotated[str, AfterValidator(_colour_map_name)], Share, Share, Share]
"""A colour map cut from one of matplotlib: its name, the first and the last share of it that are
kept, and the share of white mixed into it."""


def _means(default: str, what: str) -> Any:
    """The key of one colour.

    Parameters
    ----------
    default : str
        Default colour, `#RRGGBB` or a colour name.
    what : str
        Things drawn in this colour, words that end the description of the key.

    Returns
    -------
    Any
        Field of an expert key, with its default and description.
    """
    return expert(default, description=f"The colour of {what}.")


# %% options
class Colours(Numbers):
    """[figures.style.colours] the colour of each thing a figure draws.

    The defaults come from the palettes of Paul Tol, which stay apart for a colour-blind reader.
    """

    ink: Colour = _means("black", "the frames, the grid, the scale bar and the marker edges")
    muted: Colour = _means("#555555", "the secondary texts, such as the line under a figure")
    paper: Colour = _means("white", "the background of a figure and the halo under a text")
    observed: Colour = _means("#222222", "a measured series")
    simulated: Colour = _means("#004488", "a simulated series")
    other: Colour = _means("#BB5566", "a second law or line set beside the simulated one")
    reference: Colour = _means("#999999", "a reference line, such as the 1:1 line")
    # on a map
    outline: Colour = _means("#222222", "the limit of the catchment on a map")
    streams: Colour = _means("#004488", "the mapped streams on a map")
    outlet: Colour = _means("#BB5566", "the outlet on a map")
    station: Colour = _means("#CC3311", "the gauges and followed points on a map")
    well: Colour = _means("#EE7733", "the wells on a map, and the mapped stream heads")
    lake: Colour = _means("#4477AA", "a lake on a map and on a section")
    barrier: Colour = _means("#CC3311", "a wall on a map, a lost stream head and a raised cell")
    seepage: Colour = _means("#33BBEE", "the seepage cells of a section and the traced heads")
    seepage_cells: Colour = _means("black", "the seepage cells filled on a map")
    pathline: Colour = _means("#222222", "the particle paths drawn over a map")
    no_data: Colour = _means("#E6E6E6", "the cells that hold no value")
    # on a section
    ground: Colour = _means("#6B4423", "the ground line of a section and the ground in 3D")
    unsaturated: Colour = _means("#D9B88F", "the unsaturated part of a section")
    saturated: Colour = _means("#9CCBEE", "the saturated part of a section")
    water_table: Colour = _means("#0B5394", "the water table and the stage of a lake")
    bed: Colour = _means("#997700", "the bed of a stream, and the base of the model in 3D")
    # the terms of a budget
    recharge: Colour = _means("#4477AA", "the recharge and the rain")
    drain: Colour = _means("#BB5566", "the drains, and a losing stream reach")
    storage: Colour = _means("#228833", "the storage term of a budget")
    evapotranspiration: Colour = _means("#CCBB44", "the evapotranspiration")
    constant_head: Colour = _means("#66CCEE", "the fixed-head term of a budget")
    stream: Colour = _means("#009988", "the stream term of a budget, and a gaining reach")
    runoff: Colour = _means("#44BB99", "the runoff")
    # a calibration
    trial: Colour = _means("#9AA5AD", "a trial of a calibration")
    best: Colour = _means("#BB5566", "the trial a calibration keeps")
    band: Colour = _means("#BBCCEE", "a band or interval shaded behind a line")
    # the flow states of the ONDE network
    onde_dry: Colour = _means("#800000", "a dry stream of the ONDE network")
    onde_invisible: Colour = _means("#FF9800", "an ONDE stream with no visible flow")
    onde_low: Colour = _means("#7AFF7D", "a low ONDE flow")
    onde_acceptable: Colour = _means("#007DFF", "an acceptable ONDE flow")
    onde_visible: Colour = _means("#000080", "a visible ONDE flow")


class Ramps(Numbers):
    """[figures.style.ramps] the colour maps of the quantities that are not one of matplotlib.

    Each is written `[name, low, high, white]`: the colour map of matplotlib it is cut from, the
    first and the last share of it that are kept, and the share of white mixed into it.
    """

    relief: Ramp = expert(
        ("terrain", 0.22, 1.0, 0.0),
        description="Colours of the altitude. The default leaves out the blue of the sea.",
    )
    water_level: Ramp = expert(
        ("GnBu_r", 0.0, 0.85, 0.0),
        description="Colours of the head. The default leaves out the white end.",
    )
    water_depth: Ramp = expert(
        ("jet", 0.0, 1.0, 0.5),
        description="Colours of the depth of water, blue near the ground and red deep. The white "
        "mixed in keeps the seepage cells and the paths readable over them.",
    )
    water_age: Ramp = expert(
        ("plasma_r", 0.12, 1.0, 0.0),
        description="Colours of ages and distances. The default leaves out the yellow lost on "
        "white paper.",
    )


class Style(Numbers):
    """[figures.style] the look shared by every figure."""

    single_width: float = expert(
        85.0, gt=0, unit="mm", description='Width of a figure with width = "single", one column.'
    )
    medium_width: float = expert(
        120.0, gt=0, unit="mm", description='Width of a figure with width = "medium".'
    )
    double_width: float = expert(
        180.0, gt=0, unit="mm", description='Width of a figure with width = "double", the page.'
    )
    print_dpi: int = expert(
        300,
        ge=30,
        le=2400,
        unit="dpi",
        description="Resolution of a saved image. A journal usually asks 300 for a colour line "
        "drawing.",
    )
    screen_dpi: int = expert(
        150,
        ge=30,
        le=600,
        unit="dpi",
        description="Resolution of a figure on a screen: in a report page and in the frames of "
        "a GIF.",
    )
    tallest_map: float = expert(
        1.5,
        gt=0,
        unit="-",
        description="A map figure grows to fit its map, up to this many times its width.",
    )
    text_size: float = expert(
        8.0, gt=0, unit="pt", description="Size of the axis labels and the tick labels."
    )
    small_text_size: float = expert(
        7.0, gt=0, unit="pt", description="Size of the legends, the notes and the colour bar ticks."
    )
    title_size: float = expert(
        9.0, gt=0, unit="pt", description="Size of the title on the left of a panel."
    )
    name_size: float = expert(
        6.0, gt=0, unit="pt", description="Size of the names of the stations on a map."
    )
    tiny_size: float = expert(
        5.0,
        gt=0,
        unit="pt",
        description="Size of the line under a figure and of the values on contour lines.",
    )
    line_width: float = expert(
        0.6,
        gt=0,
        unit="pt",
        description="Width of the frames and thin lines. The map lines are drawn in multiples "
        "of it.",
    )
    data_line_width: float = expert(
        1.2, gt=0, unit="pt", description="Width of the lines that carry data."
    )
    colours: Colours = expert(
        Colours(),
        description="The colour of each thing a figure draws.",
        examples=[{"simulated": "#AA3377"}],
    )
    series_colours: tuple[Colour, ...] = expert(
        ("#4477AA", "#EE6677", "#228833", "#CCBB44", "#66CCEE", "#AA3377", "#BBBBBB"),
        min_length=1,
        description="Colours of the lines that have no meaning of their own, taken in turn: "
        "runs, stations, classes. The last one also draws the paths outside the catchment.",
    )
    ramps: Ramps = expert(
        Ramps(),
        description="The colour maps of altitude, head, water depth and age.",
        examples=[{"relief": ["gist_earth", 0.2, 1.0, 0.0]}],
    )
    log_span: float = expert(
        10.0,
        gt=1,
        unit="-",
        description="An axis or colour scale left to the figure goes log when the largest value "
        "is more than this many times the smallest.",
    )
    sun_azimuth: float = expert(
        315.0,
        ge=0,
        le=360,
        unit="deg",
        description="Direction of the light of the relief shade, clockwise from north. 315 is "
        "the north-west light of topographic maps.",
    )
    sun_altitude: float = expert(
        45.0,
        gt=0,
        le=90,
        unit="deg",
        description="Height of the light of the relief shade above the horizon.",
    )
    relief_exaggeration: float = expert(
        3.0,
        gt=0,
        unit="-",
        description="Vertical stretch of the relief before it is shaded. A lowland catchment is "
        "flat, so its slopes are raised.",
    )
    relief_opacity: float = expert(
        0.45,
        ge=0,
        le=1,
        unit="-",
        description="Largest opacity of the relief shade. A smaller value keeps the colours of "
        "the map clearer.",
    )
    relief_pixels: int = expert(
        600,
        ge=10,
        unit="pixels",
        description="Pixels of the relief shade along the longest side of the map. More is "
        "sharper and slower.",
    )
    card_row_height: float = expert(
        0.22,
        gt=0,
        unit="in",
        description="Height one line of the table of a catchment card needs. Raise it with "
        "text_size.",
    )
    card_title_height: float = expert(
        0.3, ge=0, unit="in", description="Height the title of the table of a card needs."
    )
    card_beside_aspect: float = expert(
        1.0,
        ge=0,
        unit="-",
        description="A card puts its table beside the map when the domain is at least this "
        "tall over its width, under the map when it is wider.",
    )


class SiteFigures(Numbers):
    """What the figures of a site show, `[figures.site]`."""

    locator_below: float = expert(
        0.5,
        ge=0.0,
        unit="-",
        description="A small map of the region is drawn when the site covers less than this share "
        "of its DEM.",
    )
    smallest_unit: float = expert(
        0.02,
        ge=0.0,
        le=1.0,
        unit="-",
        description="A geological unit below this share of the catchment is grouped into Other.",
    )
    max_units: int = expert(
        4,
        ge=1,
        unit="-",
        description="Most geological units the site card lists, the others are only counted.",
    )
    max_lines: int = expert(
        3,
        ge=1,
        unit="-",
        description="Most records drawn on one panel, above it each record gets its own panel.",
    )
    gap_factor: float = expert(
        1.5,
        gt=1.0,
        unit="-",
        description="The line of a record breaks where it has no sample for more than this times "
        "its usual step.",
    )
    scatter_step: float = expert(
        3.0,
        gt=0.0,
        unit="days",
        description="A record whose usual step is above this many days is drawn with dots and no "
        "line.",
    )
    scatter_gap_share: float = dev(
        0.25,
        ge=0.0,
        le=1.0,
        unit="-",
        description="A record with more than this share of its steps longer than a gap is drawn "
        "with dots.",
    )
