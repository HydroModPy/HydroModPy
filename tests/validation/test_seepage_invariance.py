"""Validate K/R invariance of the steady Dupuit seepage limit and its K-only control.

Scaling K and R by the same factor must leave the seepage mask identical cell for cell and
the water-table head within solver closure. Doubling K alone must move the seepage mask by
at least one column while leaving total surface outflow pinned at R * area.
"""

from __future__ import annotations

import numpy as np
import pytest

from hydromodpy.budget import release_per_cell
from validation_cases.cases.seepage_limit_1d import (
    CASES,
    CELL_M,
    WIDTH_M,
    seepage_mask_cells,
)
from validation_cases.grid import PETSC_LABEL, Variant, solved, variants

# Water-table invariance limits across the 1e4 K/R sweep, derived from `TOLERANCES.md` row 63
# and `bars/dupuit_seepage_limit_1d.md`, tightened to target solver closure (never above v2).
HEAD_INVARIANCE_LIMIT_M = {
    "modflow6": 1e-5,
    "modflow6_irregular_tri": 4e-7,
    "modflow6_voronoi": 2e-7,
    "modflow_nwt": 1e-6,
    "boussinesq_local": 1e-12,
    "boussinesq": 1e-12,
}

# Total outflow ratio drift limits for the K-only control (`TOLERANCES.md` row 64).
# With uniform MF6 `inner_rclose = 1e-11 m3/s` over 400 to 800 cells and total recharge 1e-3 m3/s,
# the residual floor `n_cells * inner_rclose / (R * area)` is 4e-6 to 8e-6 (row 64 bound: 1e-4);
# measured MF6 drifts are 3.4e-8 to 8.6e-8, so 1e-6 gives ~10x margin while staying 100x under 1e-4.
OUTFLOW_CONTROL_LIMIT = {
    "modflow6": 1e-6,
    "modflow6_irregular_tri": 1e-6,
    "modflow6_voronoi": 1e-6,
    "modflow_nwt": 3e-8,
    "boussinesq_local": 2e-6,
    "boussinesq": 1e-9,
}

MIN_CONTROL_CELLS = round(WIDTH_M / CELL_M)
"""At least one full column of cells must move when K doubles at fixed R."""


def _total_outflow(played) -> float:
    """Total steady surface outflow (drain or surface excess) [m3/s]."""
    release = release_per_cell(dict(played.fields))
    assert release is not None, "run produced no surface release term"
    return float(np.sum(release[-1]))


def _rows() -> list:
    base = CASES["dupuit_seepage_limit_1d"]
    out = []
    for variant in variants(base):
        marks = [pytest.mark.slow]
        marks += [pytest.mark.petsc] * (variant.label == PETSC_LABEL)
        out.append(pytest.param(variant, id=variant.label, marks=marks))
    return out


@pytest.mark.analytical
@pytest.mark.parametrize("variant", _rows())
def test_seepage_limit_kr_invariance_and_k_only_control(variant: Variant, scratch) -> None:
    """K/R scaling leaves mask and head invariant; doubling K alone moves only the mask."""
    if variant.missing:
        pytest.skip(variant.missing)
    base_case = CASES["dupuit_seepage_limit_1d"]
    h = base_case.h
    base = solved(base_case, variant, h, scratch / "base")
    base_mask = seepage_mask_cells(base)
    base_head = base.heads[-1]

    for suffix in ("_scaled_down", "_scaled_up"):
        scaled = solved(CASES[f"dupuit_seepage_limit_1d{suffix}"], variant, h, scratch / suffix[1:])
        moved = int(np.count_nonzero(seepage_mask_cells(scaled) != base_mask))
        assert moved == 0, f"{variant.label}{suffix}: seepage mask moved on {moved} cells"
        head_diff = float(np.max(np.abs(scaled.heads[-1] - base_head)))
        limit = HEAD_INVARIANCE_LIMIT_M[variant.label]
        assert head_diff <= limit, (
            f"{variant.label}{suffix}: head diff {head_diff:.3e} m exceeds {limit:.3e} m"
        )

    control = solved(CASES["dupuit_seepage_limit_1d_k_only"], variant, h, scratch / "k_only")
    moved = int(np.count_nonzero(seepage_mask_cells(control) != base_mask))
    assert moved >= MIN_CONTROL_CELLS, (
        f"{variant.label}_k_only: doubling K moved only {moved} cells (< {MIN_CONTROL_CELLS})"
    )
    outflow_drift = abs(_total_outflow(control) / _total_outflow(base) - 1.0)
    outflow_limit = OUTFLOW_CONTROL_LIMIT[variant.label]
    assert outflow_drift <= outflow_limit, (
        f"{variant.label}_k_only: outflow ratio drift {outflow_drift:.3e} exceeds {outflow_limit:.3e}"
    )
