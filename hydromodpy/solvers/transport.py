"""What the transports share: the porosity, the options of a solute, and what they store.

Water at a specific discharge q (m/s) moves through the pores at v = q / n, with n the
effective porosity (-). A particle follows v. A solute of concentration C also spreads,

    d(n sat C)/dt = div(n sat D grad C) - div(q C) + q_s C_s - decay

with sat the saturated fraction, D the dispersion (mechanical and molecular, m2/s) and q_s the
water that enters by recharge at the concentration C_s. The decay is `decay_rate * n sat C`
at first order and `decay_rate * n sat` at zero order. The water that evaporates is clean and
leaves its solute in the cell. Concentrations are in the mass per
volume of the user, kg/m3 to be SI, and times are in s in the solvers. A duration of the
project file is a text with its unit (`"30 days"`), converted to s here. The tracks of the
particles are stored in s.

The porosity is not the specific yield. The specific yield is the part of the pore water that
drains by gravity, so taking it for n makes the water too fast and the ages too young. When the
water table moves, the flow adds `Sy dh` of water and a solver of concentration counts
`n dh` of pores, so a large gap between n and Sy also dilutes the solute there.
Reference: Zheng and Bennett (2002), Applied contaminant transport modeling, Wiley.
"""

from __future__ import annotations

import warnings
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Literal

import numpy as np
from pydantic import BeforeValidator, Field, field_validator, model_validator

from hydromodpy.errors import SolverError
from hydromodpy.model import Model
from hydromodpy.options import Options
from hydromodpy.time import lengths
from hydromodpy.units import Length, parse, read_si

SECONDS_PER_DAY = 86400.0


def as_duration(value: float | str) -> float:
    """A duration in seconds from a text with its unit, `"30 days"`; a bare number is refused."""
    if not isinstance(value, str) or not parse(value)[1]:
        raise ValueError(f'write the unit, for example "{value} days"')
    return read_si(value, "time")


Duration = Annotated[float, BeforeValidator(as_duration, json_schema_input_type=float | str)]
"""A duration of a project file, in seconds: a text with its unit, `"30 days"` or `"2 h"`."""

SPENT_AFTER_HALF_LIVES = 30.0
"""Half-lives in a run above which nothing is left of a solute (a billionth): a rate per day
written where a rate per second is read gives such a number."""

BLOCK_BYTES = 256 * 1024**2
"""Memory for the concentration read at once, 256 MB."""


# --- the porosity ----------------------------------------------------------------------------


def require_porosity(porosity: float | None, model: Model, transport: str) -> None:
    """Refuse (E405) a run where neither the user nor the specific yield gives the porosity."""
    active = np.asarray(model.column.idomain) > 0
    if porosity is None and (model.Sy is None or np.any(model.Sy[active] <= 0.0)):
        raise SolverError(
            f"{transport} needs the porosity of every cell, set [transport.{transport}] porosity",
            code="E405",
        )


def porosity_of(porosity: float | None, model: Model, transport: str) -> np.ndarray:
    """The effective porosity of each cell (nlay, n): the one of the user, else Sy with a warning."""
    if porosity is not None:
        return np.full(model.column.botm.shape, float(porosity))
    require_porosity(porosity, model, transport)
    active = np.asarray(model.column.idomain) > 0
    warnings.warn(
        f"[transport.{transport}] has no porosity, so the specific yield is used: it is smaller "
        "than the porosity, and the water ages come out too young",
        UserWarning,
        stacklevel=2,
    )
    return np.where(active, model.Sy, 1.0)  # an inactive cell holds no water, any value goes


# --- the solute ------------------------------------------------------------------------------


class SoluteOptions(Options):
    """The options of a transport of concentration, for one solute named by its table label."""

    initial_concentration: float = Field(
        0.0, ge=0, description="Concentration at the start, kg/m3."
    )
    recharge_concentration: float | list[float] = Field(
        0.0, description="Concentration of the recharge, one value or one per period, kg/m3."
    )
    porosity: float | None = Field(None, gt=0, le=1, description="Effective porosity, -.")
    disp_long: Length = Field(0.0, ge=0, description="Longitudinal dispersivity, m.")
    disp_transh: float = Field(0.0, ge=0, description="Ratio of the horizontal transverse one, -.")
    disp_transv: float = Field(0.0, ge=0, description="Ratio of the vertical transverse one, -.")
    diffusion: float = Field(0.0, ge=0, description="Molecular diffusion, m2/s.")
    react_order: Literal[0, 1] | None = Field(
        None, description="Order of the decay: 1 first order, 0 zero order."
    )
    decay_rate: str = Field(
        "0 1/s",
        description='Decay rate with its unit: "0.5 1/day" at order 1, "1e-9 kg/m3/s" at order 0.',
    )
    scheme: Literal["upstream", "central", "TVD"] = Field(
        "upstream",
        description="Advection: robust, least diffusive, or sharp fronts. On triangles only "
        "upstream gains from a finer mesh.",
    )

    @field_validator("decay_rate", mode="before")
    @classmethod
    def _a_rate_carries_its_unit(cls, value: object) -> object:
        if not isinstance(value, str):
            raise ValueError(f'write the unit of the decay rate, for example "{value} 1/s"')
        return value

    @model_validator(mode="after")
    def _a_rate_has_an_order(self) -> SoluteOptions:
        if decay_per_s(self) > 0.0 and self.react_order is None:
            raise ValueError(
                "decay_rate is set and react_order is not, so nothing would decay; set "
                "react_order = 1 (1/s) or 0 (kg/m3/s)"
            )
        return self


KG_M3_S_SPELLINGS = frozenset({"kg/m3/s", "kgm-3s-1", "kgm3s-1"})
"""The spellings of kg/m3/s, the unit of a zero-order decay rate."""


def decay_per_s(options: SoluteOptions) -> float:
    """The decay rate of the solute: 1/s at order 1, kg/m3/s at order 0."""
    number, unit = parse(options.decay_rate)
    if options.react_order == 0:
        spelling = unit.strip().lower()
        for dropped in (" ", "\t", "^", "*", "."):
            spelling = spelling.replace(dropped, "")
        if spelling not in KG_M3_S_SPELLINGS:
            raise ValueError(
                f"the unit of decay_rate is {unit!r}, but a zero-order decay is in kg/m3/s; "
                'write for example "1e-9 kg/m3/s"'
            )
        return float(number)
    return float(read_si(options.decay_rate, "inverse_time"))


def recharge_concentration(options: SoluteOptions, model: Model) -> np.ndarray:
    """The concentration of the recharge in each stress period, (nper,)."""
    n_periods = int(model.time.ends.size)
    given = np.atleast_1d(np.asarray(options.recharge_concentration, dtype=float))
    if given.size not in (1, n_periods) or np.any(given < 0.0):
        raise SolverError(
            f"recharge_concentration has {given.size} values for {n_periods} periods; give one "
            "value, or one per period, none negative",
            code="E405",
        )
    return np.broadcast_to(given, (n_periods,)).copy()


def warn_if_all_decays(options: SoluteOptions, model: Model) -> None:
    """Warn when the first-order decay leaves nothing of the solute before the run ends."""
    if options.react_order != 1:
        return
    half_lives = decay_per_s(options) * float(lengths(model.time).sum()) / np.log(2.0)
    if half_lives > SPENT_AFTER_HALF_LIVES:
        warnings.warn(
            f"the run lasts {half_lives:.0f} half-lives of the solute, so nothing is left of "
            'it; decay_rate is a rate per time, for example "0.5 1/day"',
            UserWarning,
            stacklevel=2,
        )


def write_concentration(
    store,
    solute: str,
    n_times: int,
    read: Callable[[int], np.ndarray],
    transport_name: str | None = None,
) -> None:
    """Store `concentration_<slug>` and its final float64 slice in `final_state.zarr`."""
    from hydromodpy.fields import solute_slug

    first = np.asarray(read(0), dtype=float)
    block = max(1, BLOCK_BYTES // max(first.nbytes, 1))
    last_slice = first
    for start in range(0, n_times, block):
        values = [read(k) for k in range(start, min(start + block, n_times))]
        last_slice = values[-1]
        store.write_field(
            "concentration",
            np.stack(values),
            start,
            species=solute,
            transport=transport_name,
        )
    state_attrs: dict[str, object] = {"solute": str(solute), "units": "kg m-3"}
    if transport_name is not None:
        state_attrs["transport"] = str(transport_name)
    store.write_state(
        f"concentration_{solute_slug(solute)}",
        np.asarray(last_slice, dtype=np.float64),
        state_attrs,
        ("layer", "face"),
    )


# --- the particles ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Tracks:
    """The recorded positions of the particles, one row per particle, NaN after its last one."""

    x: np.ndarray  # (particle, record) m, the CRS of the mesh
    y: np.ndarray  # m
    z: np.ndarray  # m
    time: np.ndarray  # s, from the start of the run (or before end when backward)
    status: np.ndarray | None = None  # code of the solver
    reason: np.ndarray | None = None  # code of the solver


def tracks_of(particle: np.ndarray, columns: dict[str, np.ndarray]) -> Tracks:
    """The tracks of a table with one row per recorded position.

    `particle` (rows,) numbers the particle of each row; the rows of a particle are in the order
    of its path. `columns` holds x, y, z in m, time in s, and maybe status and reason.
    """
    particle = np.asarray(particle)
    order = np.argsort(particle, kind="stable")
    _, first, count = np.unique(particle[order], return_index=True, return_counts=True)
    rows = np.repeat(np.arange(count.size), count)
    record = np.arange(particle.size) - np.repeat(first, count)
    padded = {}
    for name, values in columns.items():
        padded[name] = np.full((count.size, int(count.max(initial=0))), np.nan)
        padded[name][rows, record] = np.asarray(values, dtype=float)[order]
    return Tracks(**padded)


def write_tracks(store, tracks: Tracks, transport_name: str = "particles") -> None:
    """Write particle tracks to `tables/particle_tracks.parquet` (times in s)."""
    import pandas as pd

    valid = np.isfinite(tracks.time)
    particle_idx, step_idx = np.nonzero(valid)
    data: dict[str, object] = {
        "transport": np.full(particle_idx.size, str(transport_name), dtype=object),
        "particle": particle_idx.astype(np.int64),
        "step": step_idx.astype(np.int32),
        "time": tracks.time[valid].astype(np.float64),
        "x": tracks.x[valid].astype(np.float64),
        "y": tracks.y[valid].astype(np.float64),
        "z": tracks.z[valid].astype(np.float64),
    }
    if tracks.status is not None:
        data["status"] = pd.Series(tracks.status[valid]).round().astype("Int32")
    else:
        data["status"] = pd.Series([pd.NA] * particle_idx.size, dtype="Int32")
    if tracks.reason is not None:
        data["reason"] = pd.Series(tracks.reason[valid]).round().astype("Int32")
    else:
        data["reason"] = pd.Series([pd.NA] * particle_idx.size, dtype="Int32")
    store.write_table("particle_tracks", pd.DataFrame(data))
