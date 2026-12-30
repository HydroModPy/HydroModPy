"""The water balance of a cell, and the sign rule every budget term carries.

All terms are in m3/s (the volume the solver reports for the step divided by the step
length). The sign rule is the one the solver writes, so a reader never guesses it: every
per-cell term is positive when water enters the cell and negative when it leaves it. The
storage term follows the same rule, so it is positive when water leaves storage and enters
the flow. Over one time step the sum of all the terms of a cell, storage included, is then
zero. Inflow and outflow sums both come back positive, and `percent_error` writes the imbalance
of a balance, ``100 * (in - out) / mean(in, out)``, in percent, zero when it closes.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

NO_FLUX_BELOW = -9000.0
"""A value at or below this is a no-flux marker of a solver, never a flux."""

RELEASE_TERMS = (
    "budget_drain",
    "budget_drain_to_mover",
    "budget_stream",
    "budget_lake",
    "constant_head_stream",
    "budget_surface_excess",
)
"""Budget terms whose outflow is water released to the surface."""


def mean_rate(
    rates: np.ndarray, areas: np.ndarray, lengths: np.ndarray, where: np.ndarray
) -> float:
    """The mean of a rate (time, cell) in m/s over the cells of `where` (cell,).

    Each cell counts by its area and each period by its length. NaN when nothing is finite.

    Parameters
    ----------
    rates : np.ndarray
        Rate of each period and cell, (time, cell), in m/s. From `Model.recharge`.
    areas : np.ndarray
        Area of each cell in m2, (cell,), from `grid.Grid.area`.
    lengths : np.ndarray
        Length of each period in s, (time,), from `time.lengths`.
    where : np.ndarray
        True on the cells to average over, (cell,). Set in `pipeline.fields._write_mean_recharge` or
        `runs.network.ground_of_model`.

    Returns
    -------
    float
        Mean rate in m/s, NaN when nothing is finite.
    """
    stack = np.asarray(rates, dtype=float)
    weights = np.outer(lengths, np.where(where, areas, 0.0))
    weights = np.where(np.isfinite(stack) & np.isfinite(weights), weights, 0.0)
    total = weights.sum()
    return float((np.nan_to_num(stack) * weights).sum() / total) if total > 0.0 else float("nan")


def holds_flux(signed: np.ndarray) -> np.ndarray:
    """True where an element is a finite flux, not a no-flux marker.

    Parameters
    ----------
    signed : np.ndarray
        Budget values of any shape, with no-flux markers at or below `NO_FLUX_BELOW`.

    Returns
    -------
    np.ndarray
        Boolean array of the shape of `signed`.
    """
    return np.isfinite(signed) & (signed > NO_FLUX_BELOW)


def inflow_outflow(
    stack: np.ndarray, support: np.ndarray | None = None
) -> tuple[np.ndarray, np.ndarray]:
    """Inflow and outflow per time step of a (time, layer, cell) or (time, cell) stack.

    Inflow is the sum of the positive parts and outflow the sum of the negative parts,
    so ``inflow - outflow`` is the net of the stack. Each (layer, cell) element is split
    on its own, so +1 in one layer and -0.4 in the next give an inflow of 1.0 and an
    outflow of 0.4. `support` is None (every cell), a boolean per cell, or a weight per
    cell in [0, 1]. A step where no element of the support holds a flux gives NaN on
    both sides.

    Parameters
    ----------
    stack : np.ndarray
        Budget term, (time, layer, cell) or (time, cell), positive into the cell. Set in
        `budget.budget_rows` or `solvers.boussinesq.flow._write_tables`.
    support : np.ndarray | None, optional
        Boolean or weight in [0, 1] per cell, None for every cell. Set in `budget.budget_rows`.

    Returns
    -------
    inflow : np.ndarray
        Sum of the positive parts per time step, NaN without any flux.
    outflow : np.ndarray
        Sum of the negative parts per time step, as positive values.

    Raises
    ------
    ValueError
        When `stack` or `support` has a wrong shape.
    """
    signed = np.asarray(stack, dtype="float64")
    if signed.ndim == 2:
        signed = signed[:, None, :]
    if signed.ndim != 3:
        raise ValueError(f"expected a (time, layer, cell) budget stack, got shape {signed.shape}")
    n_steps, _, n_cells = signed.shape
    cells = np.ones(n_cells, dtype=bool) if support is None else np.asarray(support)
    if cells.shape != (n_cells,):
        raise ValueError(f"the support holds {cells.size} cells and the budget stack {n_cells}")
    inflow = np.full(n_steps, np.nan)
    outflow = np.full(n_steps, np.nan)
    if cells.dtype == bool:
        for step in range(n_steps):
            kept = signed[step][:, cells]
            values = kept[holds_flux(kept)]
            if values.size:
                inflow[step] = np.sum(np.maximum(values, 0.0))
                outflow[step] = np.sum(np.maximum(-values, 0.0))
        return inflow, outflow
    weights = cells.astype("float64")
    valid = holds_flux(signed)
    clean = np.where(valid, signed, 0.0)
    counted = (valid & (weights > 0.0)).any(axis=(1, 2))
    inflow[counted] = (np.maximum(clean, 0.0).sum(axis=1) @ weights)[counted]
    outflow[counted] = (np.maximum(-clean, 0.0).sum(axis=1) @ weights)[counted]
    return inflow, outflow


def outflow_per_cell(stack: np.ndarray) -> np.ndarray:
    """Positive outflow of each cell, summed over the layers: (time, cell).

    Parameters
    ----------
    stack : np.ndarray
        Budget term, (time, layer, cell) or (time, cell), positive into the cell.

    Returns
    -------
    np.ndarray
        Positive outflow, (time, cell).
    """
    signed = np.asarray(stack, dtype="float64")
    if signed.ndim == 2:
        signed = signed[:, None, :]
    return np.where(holds_flux(signed), np.maximum(-signed, 0.0), 0.0).sum(axis=1)


def release_per_cell(budget: dict[str, np.ndarray]) -> np.ndarray | None:
    """Outflow of the release terms a budget holds, summed per cell, or None.

    Parameters
    ----------
    budget : dict[str, np.ndarray]
        Budget term name -> stack, (time, layer, cell) or (time, cell). Set in
        `runs.score.outputs_of_store.field`.

    Returns
    -------
    np.ndarray | None
        Released outflow, (time, cell), None without a term of `RELEASE_TERMS`.
    """
    terms = [budget[t] for t in RELEASE_TERMS if t in budget]
    if not terms:
        return None
    return sum(outflow_per_cell(t) for t in terms)


def percent_error(total_in: float, total_out: float, in_minus_out: float) -> float:
    """Percent discrepancy of a balance, ``100 * (in - out) / mean(in, out)``.

    Zero when the balance closes, including when both sums are zero.

    Parameters
    ----------
    total_in : float
        Sum of the inflows.
    total_out : float
        Sum of the outflows, positive, in the unit of `total_in`.
    in_minus_out : float
        Imbalance of the balance, in the unit of `total_in`.

    Returns
    -------
    float
        Discrepancy in percent.
    """
    half = 0.5 * (total_in + total_out)
    return 100.0 * in_minus_out / half if half else 0.0


def water_table_altitude(head: np.ndarray, layer_bottom: np.ndarray | None = None) -> np.ndarray:
    """Altitude of the water table at the topmost saturated layer: (time, cell) or (cell,).

    `head` is (time, layer, cell) or (layer, cell) in m, with inactive or dry cells as NaN.
    When `layer_bottom` (layer, cell) is given, a layer is saturated where `head > layer_bottom`.
    A column with no saturated layer returns NaN.

    Parameters
    ----------
    head : np.ndarray
        Head in m, (time, layer, cell) or (layer, cell), NaN on inactive or dry cells. From
        `store.mask_sentinels` or set in `solvers.modflow_nwt.flow.read`.
    layer_bottom : np.ndarray | None, optional
        Bottom of each layer in m, (layer, cell), None to take the topmost finite head. From
        `Sim.model`.

    Returns
    -------
    np.ndarray
        Altitude of the water table in m, (time, cell) or (cell,).

    Raises
    ------
    ValueError
        When `head` or `layer_bottom` has a wrong shape.
    """
    values = np.asarray(head, dtype="float64")
    if values.ndim == 2 and layer_bottom is None:
        return values.copy()
    single = values.ndim == 2
    stack = values[None, :, :] if single else values
    if stack.ndim != 3:
        raise ValueError(f"expected a (time, layer, cell) head stack, got shape {values.shape}")
    wet = np.isfinite(stack)
    if layer_bottom is not None:
        botm = np.atleast_2d(np.asarray(layer_bottom, dtype="float64"))
        if botm.shape != stack.shape[1:]:
            raise ValueError(
                f"layer_bottom has shape {botm.shape} and head has layers x cells {stack.shape[1:]}"
            )
        wet = wet & (stack > botm[None, :, :])
    wt = np.full((stack.shape[0], stack.shape[2]), np.nan, dtype="float64")
    for layer in range(stack.shape[1]):
        pick = np.isnan(wt) & wet[:, layer, :]
        wt[pick] = stack[:, layer, :][pick]
    return wt[0] if single else wt


def seepage_mask(watertable: np.ndarray, topography: np.ndarray, band_depth: float) -> np.ndarray:
    """Cells where the water table outcrops: ``watertable >= topography - band_depth / 2``.

    Parameters
    ----------
    watertable : np.ndarray
        Altitude of the water table of each cell. From `solvers.modflow_nwt.particles.water_table`.
    topography : np.ndarray
        Altitude of the surface of each cell, in the unit of `watertable`. From
        `solvers.modflow_nwt.particles.drain_bed`.
    band_depth : float
        Depth of a band, half of which is allowed below the topography.

    Returns
    -------
    np.ndarray
        True on the cells where the water table outcrops.
    """
    return np.asarray(watertable) >= np.asarray(topography) - 0.5 * band_depth


def budget_rows(terms: dict[str, np.ndarray], catchment: np.ndarray | None = None):
    """The table `budgets`: inflow and outflow of each term over the domain and the catchment, m3/s.

    A term is (time, layer, cell) or (time, cell), and each cell counts on its own side. A step the
    solver did not save a term at has no row.

    Parameters
    ----------
    terms : dict[str, np.ndarray]
        Budget term name -> stack, (time, layer, cell) or (time, cell), in m3/s. From
        `solvers.boussinesq.flow._budget_terms` or set in `solvers.modflow_nwt.flow.read`.
    catchment : np.ndarray | None, optional
        Boolean or weight per cell, from `model.descent.catchment_cells`, None for no zone.

    Returns
    -------
    pd.DataFrame
        Columns `timestep`, `zone_id`, `term`, `flux_in`, `flux_out` and `unit`.
    """
    import pandas as pd

    zones = [("domain", None)] + ([] if catchment is None else [("catchment", catchment)])
    rows = [
        (step, zone, term, inflow, outflow)
        for term, stack in terms.items()
        for zone, cells in zones
        for step, (inflow, outflow) in enumerate(zip(*inflow_outflow(stack, cells), strict=True))
        if np.isfinite(inflow)
    ]
    columns = ["timestep", "zone_id", "term", "flux_in", "flux_out"]
    out = pd.DataFrame(rows, columns=columns).assign(unit="m3 s-1")
    return out.sort_values(["timestep", "zone_id"], kind="stable", ignore_index=True)


SURFACE_TERMS = ("budget_drain", "budget_surface_excess")
"""Terms whose outflow reaches the surface by itself. What a drain hands to the mover comes back in
the flow of the streams and the lakes."""


def catchment_rows(budgets):
    """The rows of the table `budgets` over the catchment, the whole domain when it has none.

    Parameters
    ----------
    budgets : pd.DataFrame
        Table `budgets` of a run.

    Returns
    -------
    pd.DataFrame
        Rows of the zone `catchment`, else of the zone `domain`.
    """
    zones = set(budgets["zone_id"])
    return budgets[budgets["zone_id"] == ("catchment" if "catchment" in zones else "domain")]


@dataclass(frozen=True)
class Exits:
    """Where the water of the streams and the lakes leaves the catchment, by station.

    Parameters
    ----------
    at_outlet : tuple[str, ...], optional
        Last reaches of the catchment that feed a reach below it. Their `discharge` leaves.
    in_catchment : tuple[str, ...], optional
        Reaches and lakes of the catchment. Their `external_outflow` leaves.
    givers : tuple[str, ...], optional
        Stations whose `to_mover` enters the mover from the catchment, empty when the mover hands no
        water of the catchment to a feature outside it.
    takers : tuple[str, ...], optional
        Stations of the catchment whose `from_mover` comes back to it, empty as `givers`.
    mover_crosses : bool, optional
        True when the mover hands water of the catchment to a feature outside it.
    whole_domain : bool, optional
        True when the model has no delineated catchment, so the domain stands for it.
    """

    at_outlet: tuple[str, ...] = ()
    in_catchment: tuple[str, ...] = ()
    givers: tuple[str, ...] = ()
    takers: tuple[str, ...] = ()
    mover_crosses: bool = False
    whole_domain: bool = False


def catchment_series(
    budgets, series, runoff: np.ndarray | None = None, exits: Exits | None = None
) -> dict[str, np.ndarray]:
    """What leaves the catchment, from the tables `budgets` and `timeseries` of a run, in m3/s.

    With streams or lakes the discharge is the flow of the last reach of the catchment, not the one
    at the edge of the model, which also holds the water of the margin. To it are added what the
    reaches and the lakes of the catchment send out of the model, what the mover takes out of the
    catchment, and the drains whose water no stream takes. Without them it is the outflow of the
    drains and of the seepage face. The `runoff` of the land is added when no stream or lake holds
    it. The wells are counted with the sign of the budget, negative when they pump. The catchment is
    the one of the table, else the whole domain.

    Parameters
    ----------
    budgets : pd.DataFrame
        Table `budgets` of a run. From `MemoryStore.tables` or set in
        `pipeline.record.write_catchment_series`.
    series : pd.DataFrame | None
        Table `timeseries` of the run, None when it has none. Set in
        `pipeline.record.catchment_rows`.
    runoff : np.ndarray | None, optional
        Runoff of the land that no stream or lake receives, (time,), in m3/s. Set in
        `pipeline.record.catchment_rows`.
    exits : Exits | None, optional
        Where the streams and the lakes leave the catchment, None without any. From
        `model.outlet.catchment_exits`.

    Returns
    -------
    dict[str, np.ndarray]
        Name `discharge` or `well_flow` -> values per time step, in m3/s.
    """
    rows = catchment_rows(budgets)
    steps = np.unique(budgets["timestep"])

    def per_step(frame, column: str) -> np.ndarray:
        """Sum a column over the rows of each time step.

        Parameters
        ----------
        frame : pd.DataFrame
            Rows with the column `timestep`. From `budget.catchment_rows` or set in
            `budget.catchment_series`.
        column : str
            Name of the column to sum.

        Returns
        -------
        np.ndarray
            One value per time step, NaN for a step without a row.
        """
        return frame.groupby("timestep")[column].sum(min_count=1).reindex(steps).to_numpy(float)

    def of_stations(variable: str, stations: tuple[str, ...]) -> np.ndarray:
        """Sum a series over some stations.

        Parameters
        ----------
        variable : str
            Name of the series. Set in `budget.catchment_series`.
        stations : tuple[str, ...]
            Stations to sum. From `Exits`.

        Returns
        -------
        np.ndarray
            One value per time step, 0 without a row.
        """
        kept = series[(series["variable"] == variable) & series["station_id"].isin(stations)]
        return per_step(kept, "value") if len(kept) else np.zeros(steps.size)

    out = {}
    surface = rows[rows["term"].isin(SURFACE_TERMS)]
    drained = per_step(surface, "flux_out") if len(surface) else None
    moved = rows[rows["term"] == "budget_drain_to_mover"]
    if exits is not None and series is not None:
        total = of_stations("discharge", exits.at_outlet)
        total += of_stations("external_outflow", exits.in_catchment)
        if exits.mover_crosses:
            total += of_stations("to_mover", exits.givers) - of_stations("from_mover", exits.takers)
            if len(moved):
                total += per_step(moved, "flux_out")
        if drained is not None and not (exits.whole_domain and len(moved)):
            total += drained
        out["discharge"] = total if runoff is None else total + runoff
    elif drained is not None:
        out["discharge"] = drained if runoff is None else drained + runoff
    wells = rows[rows["term"] == "budget_well"]
    if len(wells):
        out["well_flow"] = per_step(wells, "flux_in") - per_step(wells, "flux_out")
    return out


# -- the solute the release terms carry out of the aquifer ---------------------------------


def _stack3(values: np.ndarray, name: str) -> np.ndarray:
    """A (time, layer, cell) float64 stack; a (time, cell) array reads as one layer.

    Parameters
    ----------
    values : np.ndarray
        Array (time, layer, cell) or (time, cell).
    name : str
        Name of the array in the refusal.

    Returns
    -------
    np.ndarray
        Stack (time, layer, cell) of float64.

    Raises
    ------
    ValueError
        When the array has neither 2 nor 3 dimensions.
    """
    stack = np.asarray(values, dtype="float64")
    if stack.ndim == 2:
        stack = stack[:, None, :]
    if stack.ndim != 3:
        raise ValueError(f"expected a (time, layer, cell) {name}, got shape {stack.shape}")
    return stack


def outflow_per_layer(stack: np.ndarray) -> np.ndarray:
    """Positive outflow of each (layer, cell), no-flux markers read as zero: (time, layer, cell).

    The per-layer twin of `outflow_per_cell`, which sums this over the layers.

    Parameters
    ----------
    stack : np.ndarray
        Budget term, (time, layer, cell) or (time, cell), positive into the cell. Set in
        `budget.release_per_layer`.

    Returns
    -------
    np.ndarray
        Positive outflow, (time, layer, cell).
    """
    signed = _stack3(stack, "budget stack")
    return np.where(holds_flux(signed), np.maximum(-signed, 0.0), 0.0)


def release_per_layer(budget: dict[str, np.ndarray]) -> np.ndarray | None:
    """Positive release outflow of each (layer, cell), or None without a release term.

    The per-layer twin of `release_per_cell`: the outflow of every release term of
    `RELEASE_TERMS`, summed layer by layer, so summing the result over the layers gives
    `release_per_cell` of the same budget.

    Parameters
    ----------
    budget : dict[str, np.ndarray]
        Budget term name -> stack, (time, layer, cell) or (time, cell).

    Returns
    -------
    np.ndarray | None
        Released outflow, (time, layer, cell), None without a release term.
    """
    terms = [budget[t] for t in RELEASE_TERMS if t in budget]
    if not terms:
        return None
    return sum(outflow_per_layer(t) for t in terms)


def _seepage_sums(concentration: np.ndarray, release: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """The released mass and the released water of each cell, both (time, cell).

    `concentration` is the (time, layer, cell) concentration in mass/m3 and `release`
    the (time, layer, cell) release outflow in m3/s, as `release_per_layer` returns it.
    A layer whose concentration is NaN, a dry cell, is left out of both sums: it carries
    no solute and its water is not counted.

    Parameters
    ----------
    concentration : np.ndarray
        Concentration, (time, layer, cell), in mass/m3.
    release : np.ndarray
        Release outflow in m3/s, (time, layer, cell), from `budget.release_per_layer`.

    Returns
    -------
    mass : np.ndarray
        Released mass flux of each cell, (time, cell), in mass/s.
    water : np.ndarray
        Released water flow of each cell, (time, cell), in m3/s.

    Raises
    ------
    ValueError
        When the two stacks have different shapes.
    """
    conc = _stack3(concentration, "concentration stack")
    outflow = _stack3(release, "release outflow")
    if conc.shape != outflow.shape:
        raise ValueError(
            f"the concentration stack holds {conc.shape} and the release outflow {outflow.shape}"
        )
    known = np.isfinite(conc)
    mass = np.where(known, outflow * conc, 0.0).sum(axis=1)
    water = np.where(known, outflow, 0.0).sum(axis=1)
    return mass, water


def mass_seepage(concentration: np.ndarray, release: np.ndarray) -> np.ndarray:
    """Solute mass the release terms carry out of each cell, in mass/s: (time, cell).

    `concentration` is the (time, layer, cell) concentration in mass/m3 and `release`
    the (time, layer, cell) release outflow in m3/s, as `release_per_layer` returns it.
    The mass of a cell is the sum over its layers of the outflow of the layer times the
    concentration of that layer,

        mass(t, c) = sum_l outflow(t, l, c) * concentration(t, l, c),

    so a release that takes its water from a lower layer is weighted with the
    concentration of that layer, not with the top one. A cell that releases nothing gives 0.
    A flow is a mean over its period and a concentration the one at its end, so a cell that
    dried in between releases water of unknown concentration, and its mass is NaN; shorter
    periods make this rare.

    Parameters
    ----------
    concentration : np.ndarray
        Concentration, (time, layer, cell), in mass/m3.
    release : np.ndarray
        Release outflow in m3/s, (time, layer, cell), from `budget.release_per_layer`.

    Returns
    -------
    np.ndarray
        Solute mass flux, (time, cell), in mass/s.
    """
    mass, water = _seepage_sums(concentration, release)
    released = np.maximum(_stack3(release, "release stack"), 0.0).sum(axis=1)
    return np.where((released > 0.0) & (water == 0.0), np.nan, mass)


def concentration_seepage(concentration: np.ndarray, release: np.ndarray) -> np.ndarray:
    """Concentration of the water the release terms carry out of each cell: (time, cell).

    The released mass over the released water, both summed over the layers that carry a
    finite concentration,

        c(t, c) = sum_l outflow_l * conc_l / sum_l outflow_l,

    so a uniform concentration over the releasing layers comes back unchanged, and a dry
    top layer does not turn the seepage into NaN when a lower layer releases the water.
    NaN where the cell releases nothing.

    Parameters
    ----------
    concentration : np.ndarray
        Concentration, (time, layer, cell), in mass/m3.
    release : np.ndarray
        Release outflow in m3/s, (time, layer, cell), from `budget.release_per_layer`.

    Returns
    -------
    np.ndarray
        Concentration in mass/m3, (time, cell), NaN where the cell releases nothing.
    """
    mass, water = _seepage_sums(concentration, release)
    return np.where(water > 0.0, mass / np.where(water > 0.0, water, 1.0), np.nan)


def mass_seepage_cumulated(mass: np.ndarray, period_lengths: np.ndarray) -> np.ndarray:
    """Cumulated mass the release terms carried out of each cell, in mass: (time, cell).

    `mass` is the (time, cell) mass flux in mass/s, as `mass_seepage` returns it, and
    `period_lengths` the length of each period in seconds, one value per step or one
    scalar for a uniform step. Each step is multiplied by the length of its period
    before it enters the sum,

        cumulated(t, c) = sum_{s <= t} mass(s, c) * period_lengths[s],

    so the result is a mass. A plain running sum of `mass` would add rates in mass/s and
    give no mass; this field is that running sum weighted by the period lengths. After a
    flux that is unknown (NaN) the sum is unknown too.

    Parameters
    ----------
    mass : np.ndarray
        Mass flux, (time, cell), in mass/s, from `budget.mass_seepage`.
    period_lengths : np.ndarray
        Length of each period in s, (time,), or one scalar for a uniform step.

    Returns
    -------
    np.ndarray
        Cumulated mass, (time, cell).

    Raises
    ------
    ValueError
        When a shape is wrong or a period length is not positive.
    """
    flux = np.asarray(mass, dtype="float64")
    if flux.ndim != 2:
        raise ValueError(f"expected a (time, cell) mass flux, got shape {flux.shape}")
    dt = np.asarray(period_lengths, dtype="float64")
    if dt.ndim == 0:
        dt = np.full(flux.shape[0], float(dt))
    if dt.shape != (flux.shape[0],):
        raise ValueError(
            f"the period lengths hold {dt.size} steps and the mass flux {flux.shape[0]}"
        )
    if not (dt > 0.0).all():
        raise ValueError(
            f"a period length is {dt.min()} s. Period lengths are positive, in seconds"
        )
    return np.cumsum(flux * dt[:, None], axis=0)
