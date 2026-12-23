"""The options of the stream-network criterion, `[network]`-shaped: one flat table of words.

`NetworkOptions` is what `prepare_network` reads once and what `score_network` takes as
keyword arguments. Every field is one line: a bare number in a TOML is SI (m, m2, s, m3/s),
a text with a unit is converted by `units.py`. The defaults are the ones `network_criterion`
always had: crossing rasterization, D8 neighbours, cell weighting, a seepage threshold of
1e-4 of the mean recharge times the cell area, a 1 L/s visible flow, a year quorum of 0.5,
and the state a run always scored: the maximal yearly extent of a transient run with
complete calendar years, the last state otherwise. A period without a complete year is refused.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Annotated, Literal

from pydantic import BeforeValidator, field_validator

from hydromodpy.options import Numbers, Options, dev, expert, needs, user
from hydromodpy.terrain.network_heads import MapLineNumbers
from hydromodpy.terrain.routing import DescentNumbers
from hydromodpy.units import Days, Length, parse, read_si

STATES = ("auto", "last", "maximal", "minimal")
"""The words `state` accepts beside a date."""

_SHARE = re.compile(r"^([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s*%$")


def as_area(value: float | str) -> float:
    """An area in m2 from a number or a text such as "0.02 km2".

    Parameters
    ----------
    value : float | str
        Area as a number in m2 or a text such as "0.02 km2".

    Returns
    -------
    float
        Area in m2.
    """
    return float(read_si(value, "area"))


Area = Annotated[float, BeforeValidator(as_area, json_schema_input_type=float | str)]
"""An area field of an options class: a number in m2 or a text with its unit."""


def parse_visible_flow(text: str) -> tuple[float, float]:
    """Read `"1 L/s"`, `"0.002 m3/s"` or `"1%"` into `(discharge_m3_s, outlet_share)`.

    A percentage is a share of the routed discharge at the outlet at the same timestep.
    A discharge needs its unit: a bare number would be read in litres by one user and in
    cubic metres by the next. `"0 L/s"` is the geometric definition.

    Parameters
    ----------
    text : str
        Visible flow such as "1 L/s", "0.002 m3/s" or "1%".

    Returns
    -------
    discharge_m3_s : float
        Discharge threshold in m3/s, 0 for a share.
    outlet_share : float
        Share of the routed outlet discharge in [0, 1], 0 for a discharge.

    Raises
    ------
    ValueError
        When a share lies outside [0, 100]% or a number carries no unit.
    """
    value = str(text).strip()
    share = _SHARE.match(value)
    if share is not None:
        fraction = float(share.group(1)) / 100.0
        if not 0.0 <= fraction <= 1.0:
            raise ValueError(f"visible_flow = {text!r} is a share outside [0, 100]%")
        return 0.0, fraction
    number, unit = parse(value)
    if not unit:
        raise ValueError(
            f"visible_flow = {text!r} carries no unit; write a discharge with its unit, "
            "such as '1 L/s', or a share of the outlet discharge, such as '1%'"
        )
    return float(read_si(value, "discharge")), 0.0


class MapWarnings(Numbers):
    """[calibration.targets.<name>.map_warnings] when a run says that the mapped streams and the
    model ground disagree. A warning changes no number."""

    closure_threshold: float = expert(
        0.90,
        gt=0.0,
        le=1.0,
        unit="-",
        description="A map is closed when every cell downhill of a mapped stream is mapped too. "
        "A warning is raised when the closed share inside the catchment is below this value.",
    )
    clipping_share: float = expert(
        0.10,
        ge=0.0,
        le=1.0,
        unit="-",
        description="Share of the mapped cells outside the catchment above which the closed share "
        "of the whole mesh may be reported as unreadable.",
    )
    clipping_gap: float = expert(
        0.05,
        ge=0.0,
        le=1.0,
        unit="-",
        description="The clipping is reported only when it also moves the closed share by more "
        "than this.",
    )


class NetworkOptions(Options):
    """How a stream network is drawn, cut and scored against the mapped one."""

    ties = (
        needs("heads_radius", ("drawn_by", "heads"), why="it lands the mapped heads on cells"),
        needs("heads_min_area", ("drawn_by", "heads"), why="it lands the mapped heads on cells"),
        needs("map_lines", ("drawn_by", "heads"), why="it reads the free ends of the map"),
    )

    drawn_by: Literal["crossing", "touch", "heads"] = expert(
        "crossing",
        description="How the mapped lines land on cells: 'crossing' keeps the cells a line "
        "crosses between two edge-sharing centres (one cell wide, the raster of the paper), "
        "'touch' keeps every cell it intersects, 'heads' traces the map down the model's own "
        "descent from its free ends.",
    )
    heads_radius: Length = expert(
        100.0,
        ge=0.0,
        description="Heads rule only: the largest distance between a mapped stream head and the "
        "centre of the cell it lands on.",
    )
    heads_min_area: Area = expert(
        20_000.0,
        ge=0.0,
        unit="m2",
        description="Heads rule only: the drained area a cell needs before a head may land on "
        "it. It keeps a head off a ridge cell next to its valley.",
        examples=["0.02 km2"],
    )
    map_lines: MapLineNumbers = dev(
        MapLineNumbers(),
        description="Heads rule only: how the free ends are read on the mapped lines.",
    )
    clip_to_catchment: bool = expert(
        True,
        description="Cut the mapped lines to the delineated catchment before drawing them, so "
        "a file and the hydrography source draw the same map.",
    )
    neighbours: Literal["D8", "D4"] = expert(
        "D8",
        description="The graph the descent walks: D8 over shared nodes (the eight neighbours "
        "of a quad), D4 over shared faces only.",
    )
    descent: DescentNumbers = dev(
        DescentNumbers(),
        description="How the ground of the mesh is filled and how the outlet is found on it.",
    )
    weighting: Literal["cell", "area"] = expert(
        "cell", description="Weights of the mean descent distances: one per cell, or per m2."
    )
    seepage_threshold: float = expert(
        1.0e-4,
        ge=0.0,
        unit="-",
        description="Share of the mean recharge times the cell area a releasing cell must "
        "exceed to seed a stream: tau_s = ratio * R_mean * a_n, in m3/s. 0 is geometric.",
    )
    state: str = expert(
        "auto",
        description="Which simulated network a transient run gives: 'auto' (the maximal yearly "
        "extent when the run has complete calendar years, the last state otherwise; a period of "
        "days without a complete year is refused), 'last', 'maximal', 'minimal', or a date "
        "YYYY-MM-DD.",
        examples=["2019-09-30"],
    )
    flowing_at_least: Days | None = expert(
        None,
        ge=0.0,
        unset="one time step",
        description="Maximal state: a cell flows in a year when it flows at least this long.",
        examples=["1 month"],
    )
    dry_at_most: Days | None = expert(
        None,
        ge=0.0,
        unset="one time step",
        description="Minimal state: a cell flows in a year when it is dry at most this long.",
        examples=["1 month"],
    )
    year_quorum: float = expert(
        0.5,
        gt=0.0,
        le=1.0,
        unit="-",
        description="Share of the scored complete years a cell must meet the extent rule in.",
    )
    visible_flow: str = expert(
        "1 L/s",
        description="The routed discharge a cell must carry to count as flowing: a discharge "
        "with its unit ('0 L/s' for the geometric rule) or a share of the outlet discharge "
        "('1%'). Field zero-flow thresholds go from 1 to 3 L/s.",
    )
    position_accuracy: Length | None = user(
        None,
        ge=0.0,
        unset="one cell",
        description="Declared positional accuracy of the map. It widens the validity length "
        "when larger than the cell.",
        examples=["25 m"],
    )
    valid_length: Length | None = expert(
        None,
        ge=0.0,
        unset="from the cell size",
        description="Upper bound on the mean distance D_optim between the two networks. Unset "
        "is twice the larger of the cell size and the position accuracy (Eq. 4 of Abherve et "
        "al., 2023).",
        examples=["150 m"],
    )
    max_catchment_mismatch: float | Literal[False] = expert(
        0.05,
        unit="-",
        description="Largest share of the delineated catchment's area the scored catchment may "
        "differ by before the comparison is refused, or false for no veto.",
    )
    map_warnings: MapWarnings = expert(
        MapWarnings(), description="When the run warns about the map."
    )

    @field_validator("state")
    @classmethod
    def _a_state_word_or_date(cls, value: str) -> str:
        if value in STATES:
            return value
        try:
            date.fromisoformat(value)
        except ValueError:
            raise ValueError(
                f"state = {value!r} is not one of {', '.join(STATES)} nor a date YYYY-MM-DD"
            ) from None
        return value

    @field_validator("visible_flow")
    @classmethod
    def _a_visible_flow(cls, value: str) -> str:
        parse_visible_flow(value)
        return value

    @field_validator("max_catchment_mismatch")
    @classmethod
    def _a_share_or_false(cls, value: float | Literal[False]) -> float | Literal[False]:
        if value is False:
            return value
        if float(value) < 0.0:
            raise ValueError(f"max_catchment_mismatch is {value}, must be a share or false")
        return float(value)
