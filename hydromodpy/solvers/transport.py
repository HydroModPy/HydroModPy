"""What the transports share: the porosity, the options of a solute, and what they store.

Water at a specific discharge q (m/s) moves through the pores at v = q / n, with n the
effective porosity (-). A particle follows v. A solute of concentration C also spreads,

    d(n sat C)/dt = div(n sat D grad C) - div(q C) + q_s C_s - decay

with sat the saturated fraction, D the dispersion (mechanical and molecular, m2/s) and q_s the
water that enters by recharge at the concentration C_s. The decay is `rate_decay * n sat C`
at first order and `rate_decay * n sat` at zero order. The water that evaporates is clean and
leaves its solute in the cell. Concentrations are in the mass per
volume of the user, kg/m3 to be SI, and times are in s in the solvers. A residence time is
read in days or years, so the tracks of the particles are stored in days.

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
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from hydromodpy.errors import SolverError
from hydromodpy.model import Model
from hydromodpy.time import lengths
from hydromodpy.units import Length

SECONDS_PER_DAY = 86400.0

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


class SoluteOptions(BaseModel):
    """The options of a transport of concentration, for one solute."""

    model_config = ConfigDict(extra="forbid")
    spc_name: str = Field(
        "NO3",
        pattern=r"^[^/\s]*[^/\s.][^/]*$",
        description="Name of the solute in the store, not made of dots alone.",
    )
    sconc_init: float = Field(0.0, ge=0, description="Concentration at the start, kg/m3.")
    sconc_input: float | list[float] = Field(
        0.0, description="Concentration of the recharge, one value or one per period, kg/m3."
    )
    porosity: float | None = Field(None, gt=0, le=1, description="Effective porosity, -.")
    disp_long: Length = Field(0.0, ge=0, description="Longitudinal dispersivity, m.")
    disp_transh: float = Field(0.0, ge=0, description="Ratio of the horizontal transverse one, -.")
    disp_transv: float = Field(0.0, ge=0, description="Ratio of the vertical transverse one, -.")
    diffu_coeff: float = Field(0.0, ge=0, description="Molecular diffusion, m2/s.")
    react_order: Literal[0, 1] | None = Field(None, description="Order of the decay.")
    rate_decay: float = Field(0.0, ge=0, description="Decay, 1/s, or kg/m3/s at order 0.")
    scheme: Literal["upstream", "central", "TVD"] = Field(
        "upstream", description="Advection: robust, least diffusive, or sharp fronts."
    )

    @model_validator(mode="after")
    def _a_rate_has_an_order(self) -> SoluteOptions:
        if self.rate_decay > 0.0 and self.react_order is None:
            raise ValueError(
                "rate_decay is set and react_order is not, so nothing would decay; set "
                "react_order = 1 (1/s) or 0 (kg/m3/s)"
            )
        return self


def recharge_concentration(options: SoluteOptions, model: Model) -> np.ndarray:
    """The concentration of the recharge in each stress period, (nper,)."""
    n_periods = int(model.time.ends.size)
    given = np.atleast_1d(np.asarray(options.sconc_input, dtype=float))
    if given.size not in (1, n_periods) or np.any(given < 0.0):
        raise SolverError(
            f"sconc_input has {given.size} values for {n_periods} periods; give one value, or one "
            "per period, none negative",
            code="E405",
        )
    return np.broadcast_to(given, (n_periods,)).copy()


def warn_if_all_decays(options: SoluteOptions, model: Model) -> None:
    """Warn when the first-order decay leaves nothing of the solute before the run ends."""
    if options.react_order != 1:
        return
    half_lives = options.rate_decay * float(lengths(model.time).sum()) / np.log(2.0)
    if half_lives > SPENT_AFTER_HALF_LIVES:
        warnings.warn(
            f"the run lasts {half_lives:.0f} half-lives of {options.spc_name}, so nothing is left "
            "of it; rate_decay is in 1/s, not per day",
            UserWarning,
            stacklevel=2,
        )


def write_concentration(
    store, options: SoluteOptions, n_times: int, read: Callable[[int], np.ndarray]
) -> None:
    """Store the concentration (time, nlay, n) of the solute. `read(k)` gives the one of time k.

    The time axis is the one the flow wrote, so the flow is read into the store first.
    """
    first = np.asarray(read(0), dtype=float)
    block = max(1, BLOCK_BYTES // max(first.nbytes, 1))
    for start in range(0, n_times, block):
        values = [read(k) for k in range(start, min(start + block, n_times))]
        store.write_field("concentration", np.stack(values), start, species=options.spc_name)


# --- the particles ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Tracks:
    """The recorded positions of the particles, one row per particle, NaN after its last one."""

    x: np.ndarray  # (particle, record) m, the CRS of the mesh
    y: np.ndarray  # m
    z: np.ndarray  # m
    time: np.ndarray  # d, from the start of the run
    status: np.ndarray | None = None  # code of the solver
    reason: np.ndarray | None = None  # code of the solver


def tracks_of(particle: np.ndarray, columns: dict[str, np.ndarray]) -> Tracks:
    """The tracks of a table with one row per recorded position.

    `particle` (rows,) numbers the particle of each row; the rows of a particle are in the order
    of its path. `columns` holds x, y, z in m, time in d, and maybe status and reason.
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


def residence_days(time: np.ndarray) -> np.ndarray:
    """The days each particle spent in the aquifer, from its release to its last position."""
    time = np.asarray(time, dtype=float)
    return np.nanmax(time, axis=1) - time[:, 0]


def write_tracks(store, tracks: Tracks) -> None:
    """Store the tracks, and where and when each particle stopped."""
    last = np.sum(np.isfinite(tracks.time), axis=1) - 1
    ends = np.arange(last.size)
    for name in ("x", "y", "z", "time"):
        values = getattr(tracks, name)
        store.write_field(f"particle_{name}", values)
        store.write_field(f"particle_endpoint_{name}", values[ends, last])
    for name in ("status", "reason"):
        values = getattr(tracks, name)
        if values is not None:
            store.write_field(f"particle_{name}", values)
