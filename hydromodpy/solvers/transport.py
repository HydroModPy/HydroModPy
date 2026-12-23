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

from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Literal

import numpy as np
from pydantic import BeforeValidator, field_validator, model_validator

from hydromodpy.errors import SolverError
from hydromodpy.events import warn
from hydromodpy.model import Model
from hydromodpy.options import Options, dev, expert, user
from hydromodpy.time import lengths
from hydromodpy.units import Length, parse, read_si

SECONDS_PER_DAY = 86400.0


def as_duration(value: float | str) -> float:
    """A duration in seconds from a text with its unit, `"30 days"`; a bare number is refused.

    Parameters
    ----------
    value : float | str
        Duration as a text with its unit, such as "30 days".

    Returns
    -------
    float
        Duration in s.

    Raises
    ------
    ValueError
        When the value is a number or a text without a unit.
    """
    if not isinstance(value, str) or not parse(value)[1]:
        raise ValueError(f'write the unit, for example "{value} days"')
    return read_si(value, "time")


Duration = Annotated[float, BeforeValidator(as_duration, json_schema_input_type=float | str)]
"""A duration of a project file, in seconds: a text with its unit, `"30 days"` or `"2 h"`."""

BLOCK_BYTES = 256 * 1024**2
"""Memory for the concentration read at once, 256 MB."""


# --- the porosity ----------------------------------------------------------------------------


def require_porosity(porosity: float | None, model: Model, transport: str) -> None:
    """Refuse (E405) a run where neither the user nor the specific yield gives the porosity.

    Parameters
    ----------
    porosity : float | None
        Effective porosity of the transport, None to use the specific yield.
    model : Model
        Model of the run.
    transport : str
        Label of the transport, written in the refusal.

    Raises
    ------
    SolverError
        When no porosity is given and the specific yield is missing or not positive in an active
        cell.
    """
    active = np.asarray(model.column.idomain) > 0
    if porosity is None and (model.Sy is None or np.any(model.Sy[active] <= 0.0)):
        raise SolverError(
            f"{transport} needs the porosity of every cell, set [transport.{transport}] porosity",
            code="E405",
        )


def porosity_of(porosity: float | None, model: Model, transport: str) -> np.ndarray:
    """The effective porosity of each cell (nlay, n): the one of the user, else Sy with a warning.

    Parameters
    ----------
    porosity : float | None
        Effective porosity of the transport, None to use the specific yield.
    model : Model
        Model of the run.
    transport : str
        Label of the transport, written in the refusal and the warning.

    Returns
    -------
    np.ndarray
        Porosity of each cell, (nlay, n). Without a given porosity, inactive cells hold 1.
    """
    if porosity is not None:
        return np.full(model.column.botm.shape, float(porosity))
    require_porosity(porosity, model, transport)
    active = np.asarray(model.column.idomain) > 0
    warn(
        f"[transport.{transport}] has no porosity, so the specific yield is used: it is smaller "
        "than the porosity, and the water ages come out too young",
    )
    return np.where(active, model.Sy, 1.0)  # an inactive cell holds no water, any value goes


# --- the solute ------------------------------------------------------------------------------


class SoluteOptions(Options):
    """The options of a transport of concentration, for one solute named by its table label."""

    initial_concentration: float = user(
        0.0, ge=0, unit="kg/m3", description="Concentration of the whole aquifer at the start."
    )
    recharge_concentration: float | list[float] = user(
        0.0,
        unit="kg/m3",
        examples=[[0.0, 0.05]],
        description="Concentration of the recharge, one value or one per period.",
    )
    porosity: float | None = user(
        None,
        gt=0,
        le=1,
        unit="-",
        unset="the specific yield, with a warning",
        examples=[0.2],
        description="Effective porosity. The solute moves at the specific discharge over it, so a "
        "smaller one makes it faster.",
    )
    disp_long: Length = user(
        0.0,
        ge=0,
        examples=["10 m"],
        description="Longitudinal dispersivity: how much a front spreads along the flow.",
    )
    disp_transh: float = user(
        0.0,
        ge=0,
        unit="-",
        examples=[0.1],
        description="Horizontal transverse dispersivity, as a ratio of `disp_long`.",
    )
    disp_transv: float = user(
        0.0,
        ge=0,
        unit="-",
        examples=[0.01],
        description="Vertical transverse dispersivity, as a ratio of `disp_long`.",
    )
    diffusion: float = user(
        0.0,
        ge=0,
        unit="m2/s",
        examples=[1e-10],
        description="Molecular diffusion of the solute in the pores.",
    )
    react_order: Literal[0, 1] | None = user(
        None,
        unset="no decay",
        examples=[1],
        description="Order of the decay: 1 in proportion to the concentration, 0 at a constant rate.",
    )
    decay_rate: str = user(
        "0 1/s",
        examples=["0.5 1/day"],
        description='Decay rate with its unit: "0.5 1/day" at order 1, "1e-9 kg/m3/s" at order 0.',
    )
    scheme: Literal["upstream", "central", "TVD"] = expert(
        "upstream",
        description="Advection: robust, least diffusive, or sharp fronts. On triangles only "
        "upstream gains from a finer mesh.",
    )
    spent_after: float = dev(
        30.0,
        gt=0,
        unit="half-life",
        description="Half-lives in the run above which a warning says that nothing is left of the "
        "solute. At 30 a billionth is left, the mark of a rate per day read as a rate per second.",
    )

    @field_validator("decay_rate", mode="before")
    @classmethod
    def _a_rate_carries_its_unit(cls, value: object) -> object:
        """A decay rate is a text with its unit."""
        if not isinstance(value, str):
            raise ValueError(f'write the unit of the decay rate, for example "{value} 1/s"')
        return value

    @model_validator(mode="after")
    def _a_rate_has_an_order(self) -> SoluteOptions:
        """A decay rate above zero needs react_order, else nothing decays."""
        if decay_per_s(self) > 0.0 and self.react_order is None:
            raise ValueError(
                "decay_rate is set and react_order is not, so nothing would decay; set "
                "react_order = 1 (1/s) or 0 (kg/m3/s)"
            )
        return self


KG_M3_S_SPELLINGS = frozenset({"kg/m3/s", "kgm-3s-1", "kgm3s-1"})
"""The spellings of kg/m3/s, the unit of a zero-order decay rate."""


def decay_per_s(options: SoluteOptions) -> float:
    """The decay rate of the solute: 1/s at order 1, kg/m3/s at order 0.

    Parameters
    ----------
    options : SoluteOptions
        Options of the solute, from `[transport.<label>]`.

    Returns
    -------
    float
        Decay rate, in 1/s at order 1 and in kg/m3/s at order 0.

    Raises
    ------
    ValueError
        When the unit of a zero-order rate is not kg/m3/s.
    """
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
    """The concentration of the recharge in each stress period, (nper,).

    Parameters
    ----------
    options : SoluteOptions
        Options of the solute, from `[transport.<label>]`.
    model : Model
        Model of the run.

    Returns
    -------
    np.ndarray
        Concentration of the recharge in each stress period, (nper,), in kg/m3.

    Raises
    ------
    SolverError
        When the number of values is neither 1 nor the number of periods, or a value is negative.
    """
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
    """Warn when the first-order decay leaves nothing of the solute before the run ends.

    Parameters
    ----------
    options : SoluteOptions
        Options of the solute, from `[transport.<label>]`.
    model : Model
        Model of the run.
    """
    if options.react_order != 1:
        return
    half_lives = decay_per_s(options) * float(lengths(model.time).sum()) / np.log(2.0)
    if half_lives > options.spent_after:
        warn(
            f"the run lasts {half_lives:.0f} half-lives of the solute, so nothing is left of "
            'it; decay_rate is a rate per time, for example "0.5 1/day"',
        )


def write_concentration(
    store,
    solute: str,
    n_times: int,
    read: Callable[[int], np.ndarray],
    transport_name: str | None = None,
) -> None:
    """Store `concentration_<slug>` and its final float64 slice in `final_state.zarr`.

    Parameters
    ----------
    store : Store
        Store of the run that receives the concentration.
    solute : str
        Name of the solute, the label of its transport. From `Sim.native`.
    n_times : int
        Number of saved times. Set in `solvers.modflow6.solute._write_concentration` or
        `solvers.modflow_nwt.solute.read`.
    read : Callable[[int], np.ndarray]
        Function that returns the concentration at one time index.
    transport_name : str | None, optional
        Name of the transport, written in the attributes, None for none.
    """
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
    """The recorded positions of the particles, one row per particle, NaN after its last one.

    Parameters
    ----------
    x : np.ndarray
        Position in the CRS of the mesh, (particle, record), in m.
    y : np.ndarray
        Position in the CRS of the mesh, (particle, record), in m.
    z : np.ndarray
        Elevation of each record, (particle, record), in m.
    time : np.ndarray
        Time of each record, (particle, record), in s from the start of the run, or before its end
        when backward.
    status : np.ndarray | None, optional
        Status code of the solver for each record, None when the solver gives none.
    reason : np.ndarray | None, optional
        Reason code of the solver for each record, None when the solver gives none.
    """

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

    Parameters
    ----------
    particle : np.ndarray
        Particle number of each row. The rows of one particle are in the order of its path. Set in
        `solvers.modflow6.particles.read` or `solvers.modflow_nwt.particles.read`.
    columns : dict[str, np.ndarray]
        One array per field of `Tracks` over the rows: x, y, z in m, time in s, and maybe status and
        reason. Set in `solvers.modflow6.particles.read` or `solvers.modflow_nwt.particles.read`.

    Returns
    -------
    Tracks
        Tracks with one row per particle, NaN after its last record.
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
    """Write particle tracks to `tables/particle_tracks.parquet` (times in s).

    Parameters
    ----------
    store : Store
        Store of the run that receives the table.
    tracks : Tracks
        Recorded positions of the particles, from `solvers.transport.tracks_of`.
    transport_name : str, optional
        Label of the transport, written in the `transport` column. From `Sim.native` or set in
        `solvers.modflow_nwt.particles.read`.
    """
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
