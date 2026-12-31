"""The fields a run computes at read, from the fields its solver stored.

A solver writes what it solves: heads, budget terms, concentrations. The quantities a
reader derives from them are computed here, once per formula, when `Run.field` asks for a
name no solver stored. Every `compute` is a pure function on xarray arrays: it receives one
DataArray per name of `needs` (the same solute for a concentration) and returns the field
on its own axes. The kernels of the formulas live in the layers below (`budget.py`,
`terrain/descent.py`, `terrain/routing.py`); this file wires them to the names of `FIELDS`.

The accumulation fields follow the stored `descent_receiver`: a per-cell release routed
down the receiver graph, so the outlet of a catchment carries the sum over the catchment.

Units are SI throughout: heads and altitudes in m, budget fluxes in m3/s, concentrations
in kg m-3, masses in kg.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

import numpy as np
import xarray as xr

import hydromodpy.budget as budget
from hydromodpy.terrain.descent import descent_graph
from hydromodpy.terrain.routing import accumulate_on_downhill_graph


# %% what a derived field is
@dataclass(frozen=True)
class Derived:
    """One field computed at read: the fields it needs, and the function that computes it.

    `one_of` names budget terms of which a run keeps some, `optional` one that changes the rule when it
    is there. The function receives the ones the run holds in a dict, after its `needs`.

    Parameters
    ----------
    needs : tuple[str, ...]
        Names of the fields the function receives.
    compute : Callable[..., xr.DataArray]
        Function that computes the field.
    one_of : tuple[str, ...], optional
        Budget terms of which a run keeps some.
    optional : tuple[str, ...], optional
        Terms that change the rule when the run holds them.
    """

    needs: tuple[str, ...]
    compute: Callable[..., xr.DataArray]
    one_of: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()


Terms = Mapping[str, xr.DataArray]


def _on_face(values: np.ndarray, template: xr.DataArray) -> xr.DataArray:
    """A (time, face) array as a DataArray carrying the time and face axes of `template`.

    Parameters
    ----------
    values : np.ndarray
        Values of shape (time, face).
    template : xr.DataArray
        Array whose time and face coordinates are taken.

    Returns
    -------
    xr.DataArray
        float64 array with the dims (time, face).
    """
    import xarray as xr

    coords = {axis: template.coords[axis] for axis in ("time", "face") if axis in template.coords}
    return xr.DataArray(np.asarray(values, dtype="float64"), dims=("time", "face"), coords=coords)


# %% water
def water_table_depth(
    water_table_altitude: xr.DataArray, ground_altitude: xr.DataArray
) -> xr.DataArray:
    """Compute the depth of the water table below land surface, never negative.

        depth(t, c) = max(ground_altitude(c) - water_table_altitude(t, c), 0),

    in m. A cell whose water table outcrops reads 0; a dry cell keeps its NaN.

    Parameters
    ----------
    water_table_altitude : xr.DataArray
        Water table altitude of each period and cell, in m.
    ground_altitude : xr.DataArray
        Ground altitude of each cell, in m.

    Returns
    -------
    xr.DataArray
        Depth in m, NaN on the dry cells.
    """
    depth = np.maximum(
        np.asarray(ground_altitude.values, dtype="float64")
        - np.asarray(water_table_altitude.values, dtype="float64"),
        0.0,
    )
    return _on_face(depth, water_table_altitude)


def seepage_mask(
    water_table_altitude: xr.DataArray, ground_altitude: xr.DataArray, terms: Terms
) -> xr.DataArray:
    """Compute the seepage cells, 1 where the water table outcrops and 0 elsewhere.

        mask(t, c) = 1 if water_table_altitude(t, c) >= ground_altitude(c) - band / 2, else 0,

    with `band` the discharge band of the drains, m, zero for most runs. A dry cell (NaN water table)
    compares False and reads 0. A solver that computes the excess of water at the surface says itself
    where it seeps: a head held at the ground is never strictly above it.

    Parameters
    ----------
    water_table_altitude : xr.DataArray
        Water table altitude of each period and cell, in m.
    ground_altitude : xr.DataArray
        Ground altitude of each cell, in m, whose attribute `drain_band_depth` gives the discharge
        band.
    terms : Terms
        Budget terms the run holds, by name. `budget_surface_excess` alone gives the mask when it is
        there.

    Returns
    -------
    xr.DataArray
        Mask of shape (time, face), 0 on the dry cells.
    """
    if "budget_surface_excess" in terms:
        excess = terms["budget_surface_excess"]
        return _on_face((budget.outflow_per_cell(excess.values) > 0.0).astype("float64"), excess)
    mask = budget.seepage_mask(
        np.asarray(water_table_altitude.values, dtype="float64"),
        np.asarray(ground_altitude.values, dtype="float64"),
        band_depth=float(ground_altitude.attrs.get("drain_band_depth", 0.0)),
    )
    return _on_face(mask.astype("float64"), water_table_altitude)


def groundwater_release(terms: Terms) -> xr.DataArray:
    """Compute the water the aquifer releases to the surface in each cell.

        release(t, c) = sum_terms sum_l max(-signed(t, l, c), 0),

    where a value at or below the no-flux marker counts as no flux, and an inflow adds nothing. The
    terms are the ones of `budget.RELEASE_TERMS` the run holds: where the streams are cells of their own
    package most of the water leaves through them, so the drains alone would show dry valleys.

    Parameters
    ----------
    terms : Terms
        Release terms the run holds, by name.

    Returns
    -------
    xr.DataArray
        Release in m3/s, of shape (time, face).
    """
    release = budget.release_per_cell({name: term.values for name, term in terms.items()})
    return _on_face(release, next(iter(terms.values())))


def drain_outflow(terms: Terms) -> xr.DataArray:
    """The release of the drains alone, with what they hand to a stream or a lake, in m3/s.

    Parameters
    ----------
    terms : Terms
        Drain terms the run holds, by name.

    Returns
    -------
    xr.DataArray
        Release of the drains in m3/s, of shape (time, face).
    """
    return groundwater_release(terms)


def accumulated_on_descent(
    flux: xr.DataArray, descent_receiver: xr.DataArray, descent_surface: xr.DataArray
) -> xr.DataArray:
    """Accumulate a per-cell flux downstream along the stored descent.

    The result is in the unit of `flux`: accumulated(t, c) = local(t, c) + sum over the donors m of
    c of accumulated(t, m), where local is the positive part of `flux`. Cells off the graph (NaN
    surface) read NaN. The graph and its donors-first order come from the stored receiver and
    surface.

    Parameters
    ----------
    flux : xr.DataArray
        Flux of each period and cell.
    descent_receiver : xr.DataArray
        Cell that receives the flux of each cell.
    descent_surface : xr.DataArray
        Surface of the descent, which orders the cells, NaN off the graph.

    Returns
    -------
    xr.DataArray
        Accumulated flux, in the unit of `flux`.
    """
    graph = descent_graph(
        np.asarray(descent_receiver.values, dtype="int64").reshape(-1),
        np.asarray(descent_surface.values, dtype="float64").reshape(-1),
    )
    return _on_face(accumulate_on_downhill_graph(graph, flux.values), flux)


def drain_outflow_accumulated(
    drain_outflow: xr.DataArray, descent_receiver: xr.DataArray, descent_surface: xr.DataArray
) -> xr.DataArray:
    """Route the drain outflow down the stored descent.

    The discharge a cell carries is its own outflow plus everything that drains through it, in m3/s.

    Parameters
    ----------
    drain_outflow : xr.DataArray
        Drain outflow of each period and cell, in m3/s.
    descent_receiver : xr.DataArray
        Cell that receives the flux of each cell.
    descent_surface : xr.DataArray
        Surface of the descent, which orders the cells, NaN off the graph.

    Returns
    -------
    xr.DataArray
        Accumulated drain outflow, in m3/s.
    """
    return accumulated_on_descent(drain_outflow, descent_receiver, descent_surface)


def groundwater_release_accumulated(
    groundwater_release: xr.DataArray, descent_receiver: xr.DataArray, descent_surface: xr.DataArray
) -> xr.DataArray:
    """The groundwater release routed down the stored descent, in m3/s.

    Parameters
    ----------
    groundwater_release : xr.DataArray
        Release of each period and cell, in m3/s.
    descent_receiver : xr.DataArray
        Cell that receives the flux of each cell.
    descent_surface : xr.DataArray
        Surface of the descent, which orders the cells, NaN off the graph.

    Returns
    -------
    xr.DataArray
        Accumulated release, in m3/s.
    """
    return accumulated_on_descent(groundwater_release, descent_receiver, descent_surface)


def _release_per_layer(terms: Terms) -> np.ndarray:
    """Compute the release of each layer from the release terms.

    Parameters
    ----------
    terms : Terms
        Release terms the run holds, by name.

    Returns
    -------
    np.ndarray
        Water released by each period, layer and cell.
    """
    return budget.release_per_layer({name: term.values for name, term in terms.items()})


# %% solute
def seepage_concentration(concentration: xr.DataArray, terms: Terms) -> xr.DataArray:
    """Compute the concentration of the water the release carries out of each cell.

        c(t, c) = sum_l outflow(t, l, c) * concentration(t, l, c) / sum_l outflow(t, l, c),

    the released mass over the released water, both summed over the layers that carry a
    finite concentration. NaN where the cell releases nothing.

    Parameters
    ----------
    concentration : xr.DataArray
        Solute concentration of each period, layer and cell, in kg m-3.
    terms : Terms
        Release terms the run holds, by name.

    Returns
    -------
    xr.DataArray
        Concentration in kg m-3, NaN where the cell releases nothing.
    """
    values = budget.concentration_seepage(concentration.values, _release_per_layer(terms))
    return _on_face(values, concentration)


def seepage_mass_flow(concentration: xr.DataArray, terms: Terms) -> xr.DataArray:
    """Compute the solute mass the release carries out of each cell.

        mass(t, c) = sum_l outflow(t, l, c) * concentration(t, l, c).

    A cell that releases nothing gives 0; a cell that releases water of unknown
    concentration (a dried layer) gives NaN.

    Parameters
    ----------
    concentration : xr.DataArray
        Solute concentration of each period, layer and cell, in kg m-3.
    terms : Terms
        Release terms the run holds, by name.

    Returns
    -------
    xr.DataArray
        Mass flow in kg s-1, 0 where nothing is released, NaN where the concentration is unknown.
    """
    values = budget.mass_seepage(concentration.values, _release_per_layer(terms))
    return _on_face(values, concentration)


def seepage_mass(seepage_mass_flow: xr.DataArray, time_bounds: xr.DataArray) -> xr.DataArray:
    """Compute the cumulative solute mass carried out since the start of the run.

        cumulated(t, c) = sum_{s <= t} mass(s, c) * L_s,

    where `L_s` is the length of period s in seconds, read from the `time_bounds` of the
    run. A plain running sum of `mass` would add rates in kg s-1 and give no mass.

    Parameters
    ----------
    seepage_mass_flow : xr.DataArray
        Mass flow of each period and cell, in kg s-1.
    time_bounds : xr.DataArray
        Start and end of each period, one row per period.

    Returns
    -------
    xr.DataArray
        Cumulated mass in kg, of shape (time, face).
    """
    edges = np.asarray(time_bounds.values)
    lengths_s = (edges[:, 1] - edges[:, 0]) / np.timedelta64(1, "s")
    values = budget.mass_seepage_cumulated(seepage_mass_flow.values, lengths_s)
    return _on_face(values, seepage_mass_flow)


# %% registry
DERIVED: dict[str, Derived] = {
    "water_table_depth": Derived(("water_table_altitude", "ground_altitude"), water_table_depth),
    "seepage_mask": Derived(
        ("water_table_altitude", "ground_altitude"),
        seepage_mask,
        optional=("budget_surface_excess",),
    ),
    "drain_outflow": Derived((), drain_outflow, one_of=("budget_drain", "budget_drain_to_mover")),
    "groundwater_release": Derived((), groundwater_release, one_of=budget.RELEASE_TERMS),
    "drain_outflow_accumulated": Derived(
        ("drain_outflow", "descent_receiver", "descent_surface"), drain_outflow_accumulated
    ),
    "groundwater_release_accumulated": Derived(
        ("groundwater_release", "descent_receiver", "descent_surface"),
        groundwater_release_accumulated,
    ),
    "seepage_concentration": Derived(
        ("concentration",), seepage_concentration, one_of=budget.RELEASE_TERMS
    ),
    "seepage_mass_flow": Derived(
        ("concentration",), seepage_mass_flow, one_of=budget.RELEASE_TERMS
    ),
    "seepage_mass": Derived(("seepage_mass_flow", "time_bounds"), seepage_mass),
}
"""The fields computed at read, by their name in `FIELDS`."""
