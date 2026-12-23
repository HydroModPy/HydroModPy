"""The data the model reads must be written in [data].

A missing map or record would only show after the terrain step, or not at all. So it is
refused at load, with the line to write. Data the run can go without (the abacus, the
inflow or the withdrawal of a lake, the series of an estimate) is not asked for.
"""

from __future__ import annotations

from hydromodpy.model.estimates import ESTIMATORS
from hydromodpy.model.properties import properties_of

GEOLOGY = "geology"


def refuse_data_the_model_reads(model, data) -> str | None:
    """Refuse a zone map, a lake footprint, a weather record or a gauge nobody wrote.

    Parameters
    ----------
    model : ModelOptions
        Options of `[model]`.
    data : object
        Options of `[data]`.

    Returns
    -------
    str | None
        Refusal sentence that says what to write, None when nothing is missing.
    """
    zones = {field.zones for field in properties_of(model, transient=False).values()}
    if GEOLOGY in zones and GEOLOGY not in model.zones and data.geology is None:
        return '[model] reads zones = "geology": write [data] geology = "brgm_1m" or a map file'
    if data.lake_geometry is None and model.lakes:
        return '[model.lakes] needs the lake footprints: write [data] lake_geometry = "lakes.shp"'
    ocean = model.boundaries.get("ocean")
    if ocean is not None and ocean.level is not None and data.sea_level is None:
        return f'boundaries.ocean level = "{ocean.level}" reads a record: write [data] sea_level = "shom"'
    if data.pet is not None and data.pet.formula is not None and data.temperature is None:
        return '[data] pet formula reads the temperature: write [data] temperature = "sim2"'
    return _missing_of_the_formula(data) or _missing_of_the_closure(data)


def _missing_of_the_formula(data) -> str | None:
    """The weather a [data] recharge formula computes the recharge from.

    Parameters
    ----------
    data : object
        Options of `[data]`.

    Returns
    -------
    str | None
        Refusal sentence, None when the recharge formula has its weather or none is set.
    """
    name = data.recharge.formula if data.recharge is not None else None
    if name is None:
        return None
    if name not in ESTIMATORS:
        return f"[data] recharge formula {name!r} is not one of {', '.join(ESTIMATORS)}"
    for kind in ESTIMATORS[name][0]:
        if getattr(data, kind) is None:
            return f'[data] recharge formula = "{name}" reads {kind}: write [data] {kind} = "..."'
    return None


def _missing_of_the_closure(data) -> str | None:
    """The recharge a closure scales, and the gauge it closes the volume on.

    Parameters
    ----------
    data : object
        Options of `[data]`.

    Returns
    -------
    str | None
        Refusal sentence, None when the closure has what it reads or none is set.
    """
    if data.closure is None:
        return None
    if data.recharge is None or not (data.recharge.sources or data.recharge.formula):
        return '[data] closure scales the loaded recharge: write [data] recharge = "..."'
    if data.closure.factor is None and data.discharge is None:
        return '[data] closure reads a gauge: write [data] discharge = "...", or a factor'
    return None


RULES = {"refuse_data_the_model_reads": (("model", "data"), refuse_data_the_model_reads)}
