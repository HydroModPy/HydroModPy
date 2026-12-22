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

from pydantic import BeforeValidator, Field, field_validator, model_validator

from hydromodpy.options import Options
from hydromodpy.units import Days, Length, parse, read_si

DEFAULT_STATE = "auto"
"""The state a run scores by default: the maximal extent of a transient run with complete
calendar years, the last state of a steady run."""

STATES = ("auto", "last", "maximal", "minimal")
"""The words `state` accepts beside a date."""

DEFAULT_VISIBLE_FLOW = "1 L/s"
"""1 L/s: the routed discharge a cell must carry to count as flowing in a yearly extent
mask. The low end of the field zero-flow thresholds in use (1 to 3 L/s) and of the
simulated discharges compared in the literature (10 L/s)."""

DEFAULT_HEADS_RADIUS_M = 100.0
"""How far a mapped head may land from the centre of its cell, in m."""

DEFAULT_HEADS_MIN_AREA_M2 = 0.02e6
"""0.02 km2: the drained area a landing cell needs under the heads rule, in m2."""

DEFAULT_YEAR_QUORUM = 0.5
"""Share of the scored years a cell must meet the extent rule in, to enter the
climatological mask."""

DEFAULT_SEEPAGE_THRESHOLD = 1.0e-4
"""Default fraction of the mean basin recharge a releasing cell must exceed to seed a
stream: tau_s(n) = ratio * R_mean * a_n, a specific flux in m3/s."""

DEFAULT_MAX_CATCHMENT_MISMATCH = 0.05
"""Largest share of the delineated catchment's area the scored catchment may differ by."""

_SHARE = re.compile(r"^([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s*%$")


def as_area(value: float | str) -> float:
    """An area in m2 from a number or a text such as "0.02 km2"."""
    return float(read_si(value, "area"))


Area = Annotated[float, BeforeValidator(as_area, json_schema_input_type=float | str)]
"""An area field of an options class: a number in m2 or a text with its unit."""


def parse_visible_flow(text: str) -> tuple[float, float]:
    """Read `"1 L/s"`, `"0.002 m3/s"` or `"1%"` into `(discharge_m3_s, outlet_share)`.

    A percentage is a share of the routed discharge at the outlet at the same timestep.
    A discharge needs its unit: a bare number would be read in litres by one user and in
    cubic metres by the next. `"0 L/s"` is the geometric definition.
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


class NetworkOptions(Options):
    """How a stream network is drawn, cut and scored against the mapped one."""

    drawn_by: Literal["crossing", "touch", "heads"] = Field(
        "crossing",
        description="How the mapped lines land on cells: 'crossing' keeps the cells a line "
        "crosses between two edge-sharing centres (one cell wide, the raster of the paper), "
        "'touch' keeps every cell it intersects, 'heads' traces the map down the model's own "
        "descent from its free ends.",
    )
    heads_radius: Length = Field(
        DEFAULT_HEADS_RADIUS_M,
        description="Heads rule only: the largest distance in m between a mapped stream head "
        "and the centre of the cell it lands on.",
    )
    heads_min_area: Area = Field(
        DEFAULT_HEADS_MIN_AREA_M2,
        description="Heads rule only: the drained area in m2 a cell needs before a head may "
        "land on it, 0.02 km2 by default.",
    )
    clip_to_catchment: bool = Field(
        True,
        description="Cut the mapped lines to the delineated catchment before drawing them, so "
        "a file and the hydrography source draw the same map.",
    )
    neighbours: Literal["D8", "D4"] = Field(
        "D8",
        description="The graph the descent walks: D8 over shared nodes (the eight neighbours "
        "of a quad), D4 over shared faces only.",
    )
    weighting: Literal["cell", "area"] = Field(
        "cell", description="Weights of the mean descent distances: one per cell, or per m2."
    )
    seepage_threshold: float = Field(
        DEFAULT_SEEPAGE_THRESHOLD,
        ge=0.0,
        description="Share of the mean recharge times the cell area a releasing cell must "
        "exceed to seed a stream: tau_s = ratio * R_mean * a_n, in m3/s. 0 is geometric.",
    )
    state: str = Field(
        DEFAULT_STATE,
        description="Which simulated network a transient run gives: 'auto' (the maximal yearly "
        "extent when the run has complete calendar years, the last state otherwise; a period of "
        "days without a complete year is refused), 'last', 'maximal', 'minimal', or a date "
        "YYYY-MM-DD.",
    )
    flowing_at_least: Days | None = Field(
        None,
        description="Maximal state: a cell flows in a year when it flows at least this long, "
        "one step by default.",
    )
    dry_at_most: Days | None = Field(
        None,
        description="Minimal state: a cell flows in a year when it is dry at most this long, "
        "one step by default.",
    )
    year_quorum: float = Field(
        DEFAULT_YEAR_QUORUM,
        gt=0.0,
        le=1.0,
        description="Share of the scored complete years a cell must meet the extent rule in.",
    )
    visible_flow: str = Field(
        DEFAULT_VISIBLE_FLOW,
        description="The routed discharge a cell must carry to count as flowing: a discharge "
        "with its unit ('1 L/s', '0 L/s' for the geometric rule) or a share of the outlet "
        "discharge ('1%').",
    )
    position_accuracy: Length | None = Field(
        None,
        description="Declared positional accuracy of the map in m; unset reads one cell. It "
        "widens the validity length when larger than the cell.",
    )
    valid_length: Length | None = Field(
        None,
        description="Upper bound on D_optim in m; unset is twice the larger of the cell size "
        "and the position accuracy (Eq. 4 of Abherve et al., 2023).",
    )
    max_catchment_mismatch: float | Literal[False] = Field(
        DEFAULT_MAX_CATCHMENT_MISMATCH,
        description="Largest share of the delineated catchment's area the scored catchment may "
        "differ by before the comparison is refused, or false for no veto.",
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

    @model_validator(mode="after")
    def _heads_keys_need_heads(self) -> NetworkOptions:
        if self.drawn_by != "heads":
            given = [
                name for name in ("heads_radius", "heads_min_area") if name in self.model_fields_set
            ]
            if given:
                raise ValueError(
                    f"{', '.join(given)} need drawn_by = 'heads'; "
                    "they land the mapped heads on cells"
                )
        return self
