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
