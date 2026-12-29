"""The options of `[model] recharge` and `[model.evapotranspiration]`, and their refusals.

A rate written here is a `Series` of velocities, its unit written. Beside a record of
`[data]`, the same table only says how the model reads it: the rate of the steady periods
and the way the record reaches the cells.
"""

from __future__ import annotations

from typing import Annotated, Literal

import numpy as np
from pydantic import BeforeValidator, model_validator

from hydromodpy.mesh.inputs import LUMPED
from hydromodpy.model.boundaries import check_series, written_numbers
from hydromodpy.model.climate import InverseDistance, WeatherLimits
from hydromodpy.model.dated import RateSeries, Series, _unit_is_written
from hydromodpy.options import Options, expert, needs, user
from hydromodpy.units import Length, as_rate, to_si


def _steady_rate(value: object) -> object:
    """Read a written `steady_rate`.

    Parameters
    ----------
    value : object
        "mean", "first" or a rate with its unit.

    Returns
    -------
    object
        The text "mean" or "first", else the rate in m/s.
    """
    return value if value in ("mean", "first") else as_rate(value)


SteadyRate = Annotated[
    Literal["mean", "first"] | float,
    BeforeValidator(_steady_rate, json_schema_input_type=float | str),
]
"""The rate of a steady period: `"mean"`, `"first"`, or a rate with its unit, in m/s."""


class CellForcing(Options):
    """How a rate fills the steady periods and the cells."""

    ties = (needs("idw", ("interpolation", "idw")),)

    steady_rate: SteadyRate = user(
        "mean",
        unit="m/s",
        examples=["first", "250 mm/year"],
        description='Rate of a steady period: "mean" of all the periods by their length, the one '
        'of the "first" period, or a rate with its unit.',
    )
    spread: Literal["auto", "uniform", "distributed"] = user(
        "auto",
        description='A record on the cells: "uniform" takes the catchment mean, "distributed" '
        'the grid or the stations around the cell; "auto" distributes grids only.',
    )
    interpolation: Literal["nearest", "linear", "idw", "area"] = expert(
        "nearest",
        description="Way a grid or stations reach a cell: the nearest one, a plane between three, "
        "the neighbours by their distance (idw), or the area of each pixel on the cell, which "
        "keeps the volume.",
    )
    idw: InverseDistance = expert(
        InverseDistance(), description='Neighbours and power read by interpolation = "idw".'
    )


class RechargeOptions(Series, CellForcing):
    """[model] recharge: the recharge as a rate, or how the record of [data.recharge] is read."""

    negative: Literal["evapotranspiration", "refuse"] = expert(
        "evapotranspiration",
        description="A negative rate is taken from the water table as evapotranspiration, or "
        "refused.",
    )

    @model_validator(mode="after")
    def _steady_rate_fits(self) -> RechargeOptions:
        """A negative steady_rate needs negative = "evapotranspiration"."""
        rate = self.steady_rate
        if self.negative == "refuse" and isinstance(rate, float) and rate < 0.0:
            raise ValueError('a negative steady_rate needs negative = "evapotranspiration"')
        return self

    @property
    def has_series(self) -> bool:
        """Whether a rate is written here."""
        return any(getattr(self, way) is not None for way in Series.choices[0])

    def is_zero(self) -> bool:
        """Whether every written rate is zero. A file is not known before it is read.

        Returns
        -------
        bool
            True when no file is named and every written number is zero.
        """
        records = [part.path for part in (self, *(self.pieces or ()))]
        return all(path is None for path in records) and not np.any(
            written_numbers(self, "velocity")
        )

    @model_validator(mode="after")
    def _is_written_once(self) -> RechargeOptions:
        """A rate written here has its unit, and unit is written with a rate only."""
        if not self.has_series:
            if self.unit is not None:
                raise ValueError("unit goes with a rate written here, remove it")
            return self
        super()._is_written_once()
        _unit_is_written(self)
        check_series(self, "velocity", non_negative=self.negative == "refuse")
        return self

    def refuse_beyond(self, limits: WeatherLimits) -> None:
        """Refuse a written rate over the largest daily rain: its unit is wrong.

        Parameters
        ----------
        limits : WeatherLimits
            Bounds on the weather, whose `max_rain` is in mm/day.

        Raises
        ------
        ValueError
            When a written rate exceeds the largest daily rain.
        """
        if not self.has_series:
            return
        numbers = written_numbers(self, "velocity")
        peak = float(np.max(np.abs(numbers), initial=0.0)) / to_si(1.0, "mm/day", "velocity")
        if peak > limits.max_rain:
            raise ValueError(
                f"[model] recharge reaches {peak:g} mm/day, beyond any daily rainfall, check the unit"
            )


class EtpOptions(CellForcing):
    """[model.evapotranspiration] the uptake from the water table, linear down to a depth.

    The full rate leaves while the head is over the extraction surface, and nothing leaves once
    the head is `extinction_depth` under it.
    """

    extinction_depth: Length | None = user(
        None,
        gt=0.0,
        unit="m",
        unset="2 m under a potential rate or the demand a soil left, 1 m under a negative recharge",
        examples=["2 m"],
        description="Depth under the extraction surface where the uptake stops. A larger depth "
        "takes water from a deeper water table.",
        fit="linear",
    )
    surface_offset: Length | None = user(
        None,
        ge=0.0,
        unit="m",
        unset="2 m under a potential rate, 0 under a negative recharge or the demand a soil left",
        examples=["0.5 m"],
        description="Depth of the extraction surface under the ground. With a soil it counts from "
        "the level of the drains.",
    )
    rate: RateSeries | None = user(
        None,
        unset="the rate of [data.pet], or what the soil left unmet, or the negative recharge",
        examples=[{"value": 2.0, "unit": "mm/day"}],
        description="Potential evapotranspiration the water table is asked for.",
    )

    def extraction(self, source: Literal["rate", "deficit", "soil"]) -> tuple[float, float]:
        """The surface offset and the extinction depth (m) under what is taken.

        An unset key depends on what is taken only: a potential rate, a recharge deficit alone, or
        the demand a soil left. A table that writes neither key gives what no table gives.

        Parameters
        ----------
        source : Literal['rate', 'deficit', 'soil']
            What is taken, a potential "rate", a recharge "deficit" or the demand a "soil" left.

        Returns
        -------
        offset : float
            Depth of the extraction surface under the ground, in m.
        depth : float
            Extinction depth under that surface, in m.
        """
        offset, depth = {"rate": (2.0, 2.0), "deficit": (0.0, 1.0), "soil": (0.0, 2.0)}[source]
        return (
            offset if self.surface_offset is None else float(self.surface_offset),
            depth if self.extinction_depth is None else float(self.extinction_depth),
        )

    @model_validator(mode="after")
    def _rate_is_positive(self) -> EtpOptions:
        """rate is never negative."""
        if self.rate is not None:
            check_series(self.rate, "velocity", non_negative=True)
        return self


# -- refusals that read other sections ---------------------------------------------------


def refuse_a_rate_written_twice(model, data) -> str | None:
    """Refuse a rate written in [model] beside the record of [data] that would replace it.

    Parameters
    ----------
    model : ModelOptions
        The `[model]` table.
    data : DataOptions
        The `[data]` table.

    Returns
    -------
    str | None
        Refusal sentence, None when each rate is given once.
    """
    if model.recharge is not None and model.recharge.has_series and data.recharge is not None:
        return (
            "[model] recharge writes a rate and [data.recharge] loads one: keep one, beside "
            "[data.recharge] write only steady_rate, spread, interpolation or negative"
        )
    etp = model.evapotranspiration
    if etp is not None and etp.rate is not None and data.pet is not None:
        return "[model.evapotranspiration] rate and [data.pet] both give the rate: keep one"
    return None


def refuse_a_correction_without_a_record(data) -> str | None:
    """Refuse a factor or a scenario when [data.recharge] loads nothing to correct.

    Parameters
    ----------
    data : DataOptions
        The `[data]` table.

    Returns
    -------
    str | None
        Refusal sentence, None when `factor` and `scenario` have a record to correct.
    """
    record = data.recharge
    if record is None or record.sources or record.formula is not None:
        return None
    if record.factor == 1.0 and record.scenario is None:
        return None
    return (
        "[data.recharge] factor and scenario correct a loaded record and none is loaded: "
        "write [[data.recharge.sources]], or remove them and write the rate in [model] recharge"
    )


def refuse_a_recharge_formula_the_run_cannot_take(data, run) -> str | None:
    """Refuse the one annual rate of a formula in a transient run.

    Parameters
    ----------
    data : DataOptions
        The `[data]` table.
    run : RunOptions
        The `[run]` table.

    Returns
    -------
    str | None
        Refusal sentence, None without a formula or in a steady run.
    """
    formula = data.recharge.formula if data.recharge is not None else None
    if formula is None or run.regime == "steady":
        return None
    return f'[data.recharge] formula = "{formula}" gives one rate: write [run] regime = "steady"'


def refuse_a_volume_closure_the_run_cannot_take(model, data) -> str | None:
    """Refuse the volume closure where the recharge is computed or already scaled.

    Parameters
    ----------
    model : ModelOptions
        The `[model]` table.
    data : DataOptions
        The `[data]` table.

    Returns
    -------
    str | None
        Refusal sentence, None when the closure applies or is not written.
    """
    if data.closure is None:
        return None
    if model.soil is not None:
        return "[data] closure scales a loaded recharge, not the one of [model.soil]"
    if data.recharge is not None and data.recharge.factor != 1.0:
        return "[data] closure and [data.recharge] factor both scale the recharge: keep one"
    if data.recharge is not None and data.recharge.formula is not None:
        return "[data] closure does not scale a [data.recharge] formula: remove one"
    return None


def refuse_a_point_method_under_a_lumped_mesh(model, mesh) -> str | None:
    """Refuse a point interpolation on a mesh of one cell, which only an area weighting fills.

    Parameters
    ----------
    model : ModelOptions
        The `[model]` table.
    mesh : MeshOptions
        The `[mesh]` table.

    Returns
    -------
    str | None
        Refusal sentence, None when the interpolation suits the mesh.
    """
    if mesh.engine not in LUMPED:
        return None
    for name, section in (
        ("[model] recharge", model.recharge),
        ("[model.evapotranspiration]", model.evapotranspiration),
    ):
        if section is None or "interpolation" not in section.model_fields_set:
            continue
        if section.interpolation != "area":
            return (
                f"{name} interpolation = {section.interpolation!r} on a {mesh.engine!r} mesh of "
                'one cell: write "area"'
            )
    return None
