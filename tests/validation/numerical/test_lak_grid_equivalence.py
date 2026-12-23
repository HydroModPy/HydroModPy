"""The same lake and aquifer on a quad, a triangle and a Voronoi mesh give the same answer.

The meshes are built in `lak_cases`. The stages and the steady lake-aquifer exchange of an
irregular mesh stay within a tolerance of the quad grid.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.store import MemoryStore

from .lak_cases import (
    GRID_EQUIVALENCE_TOLERANCES,
    PLEASANT,
    base_runtime,
    budget_percent_per_period,
    exchange_flux_per_period,
    irregular_lake_cells,
    max_budget_percent,
    pleasant_model,
    solve_case,
    stage_per_period,
    triangle_grid,
    voronoi_grid,
)

_KIND_GRID = {"triangle": triangle_grid, "voronoi": voronoi_grid}


@dataclass(frozen=True)
class GridRun:
    """One leg of the cross-grid comparison."""

    label: str
    n_cells: int
    is_structured: bool
    n_lake_cells: int
    period_stages: tuple[float, ...]
    steady_exchange_m3_per_s: float
    max_budget_percent: float


def _run_leg(scratch: Path, name: str, grid=None, lake_cells=None) -> GridRun:
    case = PLEASANT
    model = pleasant_model(case, grid=grid, name=name, lake_cells=lake_cells)
    runtime = base_runtime()
    if grid is not None and grid.shape is None and grid.engine == "triangle":
        # The tolerances of the triangle leg are set for plain NPF.
        runtime["xt3d"] = False
    sim = solve_case(model, name, scratch / name, **runtime)
    store = MemoryStore()
    mf6.read(sim, store)
    assert "head" in store.fields
    stages = stage_per_period(sim, case.n_periods)
    budget_csv = sim.folder / f"{sim.native['sim_name']}.lak.budget.csv"
    exchange = exchange_flux_per_period(budget_csv, case.n_periods)
    cells = lake_cells if lake_cells is not None else case.lake_cells
    return GridRun(
        label=name,
        n_cells=model.grid.n_cells,
        is_structured=model.grid.shape is not None,
        n_lake_cells=len(cells),
        period_stages=stages,
        steady_exchange_m3_per_s=exchange[0],
        max_budget_percent=max_budget_percent(budget_csv),
    )


@pytest.mark.transient
@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.fast
@pytest.mark.allow_subprocess
def test_lak_regular_grid_closes_its_budget(scratch: Path) -> None:
    case = PLEASANT
    regular = _run_leg(scratch, "lakplsnt")
    budget_tol = GRID_EQUIVALENCE_TOLERANCES["triangle"]["budget"]

    assert regular.is_structured
    assert regular.n_cells == case.n_cells
    assert regular.n_lake_cells == len(case.lake_cells)
    assert len(regular.period_stages) == case.n_periods

    budget_limit = float(budget_tol["budget_percent_discrepancy"])
    assert regular.max_budget_percent <= budget_limit, (
        f"regular max_budget_percent={regular.max_budget_percent:.6g} > {budget_limit}"
    )
    abacus_stage_max = case.abacus_rows[-1][0]
    for stage in regular.period_stages:
        assert case.bed_elevation_m < stage < abacus_stage_max


@pytest.mark.transient
@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.fast
@pytest.mark.allow_subprocess
@pytest.mark.parametrize("kind", ["triangle", "voronoi"])
def test_lak_regular_and_irregular_grids_agree(kind: str, scratch: Path) -> None:
    case = PLEASANT
    tolerances = GRID_EQUIVALENCE_TOLERANCES[kind]
    grid = _KIND_GRID[kind](case)
    lake_cells = irregular_lake_cells(grid, case)
    regular = _run_leg(scratch / "regular", "lakplsnt")
    irregular = _run_leg(scratch / "irregular", "lakplsnt_tri", grid=grid, lake_cells=lake_cells)
    assert not irregular.is_structured
    assert regular.is_structured
    assert irregular.n_cells > regular.n_cells, (
        f"irregular n_cells={irregular.n_cells} <= regular {regular.n_cells}"
    )
    min_cells = int(tolerances["mesh"]["min_irregular_lake_cells"])
    assert irregular.n_lake_cells >= min_cells, (
        f"n_irregular_lake_cells={irregular.n_lake_cells} < {min_cells}"
    )
    n_periods = len(regular.period_stages)
    assert n_periods == case.n_periods
    assert len(irregular.period_stages) == n_periods

    # Grid independence.
    max_abs_stage_diff_m = max(
        abs(r - i) for r, i in zip(regular.period_stages, irregular.period_stages, strict=True)
    )
    stage_limit = float(tolerances["stage"]["max_abs_stage_diff_m"])
    assert max_abs_stage_diff_m <= stage_limit, (
        f"max_abs_stage_diff_m={max_abs_stage_diff_m:.6g} > {stage_limit}"
    )
    reg = regular.steady_exchange_m3_per_s
    irr = irregular.steady_exchange_m3_per_s
    steady_exchange_rel_diff = abs(reg - irr) / abs(reg) if reg != 0.0 else abs(irr)
    exch_limit = float(tolerances["exchange"]["steady_exchange_rel_diff"])
    assert steady_exchange_rel_diff <= exch_limit, (
        f"steady_exchange_rel_diff={steady_exchange_rel_diff:.6g} "
        f"(regular {reg:.6g}, irregular {irr:.6g} m3/s) > {exch_limit}"
    )
    budget_limit = float(tolerances["budget"]["budget_percent_discrepancy"])
    assert irregular.max_budget_percent <= budget_limit, (
        f"irregular max_budget_percent={irregular.max_budget_percent:.6g} > {budget_limit}"
    )
    assert regular.max_budget_percent <= budget_limit, (
        f"regular max_budget_percent={regular.max_budget_percent:.6g} > {budget_limit}"
    )
    bed = case.bed_elevation_m
    abacus_stage_max = case.abacus_rows[-1][0]
    for stage in (*regular.period_stages, *irregular.period_stages):
        assert bed < stage < abacus_stage_max
