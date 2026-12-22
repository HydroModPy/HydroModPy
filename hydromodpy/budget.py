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

import numpy as np

NO_FLUX_BELOW = -9000.0
"""A value at or below this is a no-flux marker of a solver, never a flux."""

RELEASE_TERMS = (
    "drain",
    "drain_to_mover",
    "stream",
    "lake",
    "constant_head_stream",
    "surface_excess",
)
"""Budget terms whose outflow is water released to the surface."""


def holds_flux(signed: np.ndarray) -> np.ndarray:
    """True where an element is a finite flux, not a no-flux marker."""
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
    """Positive outflow of each cell, summed over the layers: (time, cell)."""
    signed = np.asarray(stack, dtype="float64")
    if signed.ndim == 2:
        signed = signed[:, None, :]
    return np.where(holds_flux(signed), np.maximum(-signed, 0.0), 0.0).sum(axis=1)


def release_per_cell(budget: dict[str, np.ndarray]) -> np.ndarray | None:
    """Outflow of the release terms a budget holds, summed per cell, or None."""
    terms = [budget[t] for t in RELEASE_TERMS if t in budget]
    if not terms:
        return None
    return sum(outflow_per_cell(t) for t in terms)


def percent_error(total_in: float, total_out: float, in_minus_out: float) -> float:
    """Percent discrepancy of a balance, ``100 * (in - out) / mean(in, out)``.

    Zero when the balance closes, including when both sums are zero.
    """
    half = 0.5 * (total_in + total_out)
    return 100.0 * in_minus_out / half if half else 0.0


def seepage_mask(watertable: np.ndarray, topography: np.ndarray, band_depth: float) -> np.ndarray:
    """Cells where the water table outcrops: ``watertable >= topography - band_depth / 2``."""
    return np.asarray(watertable) >= np.asarray(topography) - 0.5 * band_depth


# -- the solute the release terms carry out of the aquifer ---------------------------------


def _stack3(values: np.ndarray, name: str) -> np.ndarray:
    """A (time, layer, cell) float64 stack; a (time, cell) array reads as one layer."""
    stack = np.asarray(values, dtype="float64")
    if stack.ndim == 2:
        stack = stack[:, None, :]
    if stack.ndim != 3:
        raise ValueError(f"expected a (time, layer, cell) {name}, got shape {stack.shape}")
    return stack


def outflow_per_layer(stack: np.ndarray) -> np.ndarray:
    """Positive outflow of each (layer, cell), no-flux markers read as zero: (time, layer, cell).

    The per-layer twin of `outflow_per_cell`, which sums this over the layers.
    """
    signed = _stack3(stack, "budget stack")
    return np.where(holds_flux(signed), np.maximum(-signed, 0.0), 0.0)


def release_per_layer(budget: dict[str, np.ndarray]) -> np.ndarray | None:
    """Positive release outflow of each (layer, cell), or None without a release term.

    The per-layer twin of `release_per_cell`: the outflow of every release term of
    `RELEASE_TERMS`, summed layer by layer, so summing the result over the layers gives
    `release_per_cell` of the same budget.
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
