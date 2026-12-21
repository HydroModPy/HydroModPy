"""LAK grid-equivalence validation (regular quad vs triangle and Voronoi), ported from the v2.

v2: REF/tests/validation/numerical/transient/test_lak_grid_equivalence.py with
REF/validation_cases/numerical/transient/lak_pleasant_transient/ (grid_equivalence.py,
cross_grid.py, tolerances_grid_equivalence{,_voronoi}.toml).

The same lake-aquifer problem is solved through the target solver on the 15x15 quad grid
and on the v2's jittered triangle / mirrored-seed Voronoi meshes (rebuilt in `lak_cases`).
Every assertion keeps the v2 numbers and metric; the comment gives the v2 line it comes from.
The target has no metric recorder, so the metric asserts stay plain and print the measured
margin in the assertion message.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from hydromodpy.solvers import mf6
from hydromodpy.store import MemoryStore

from .lak_cases import (
    GRID_EQUIVALENCE_TOLERANCES,
    ORACLE_CASES,
    PLEASANT,
    base_runtime,
    budget_percent_per_period,
    compare_with_snapshot,
    exchange_flux_per_period,
    irregular_lake_cells,
    max_budget_percent,
    pleasant_model,
    solve_case,
    stage_per_period,
    triangle_grid,
    voronoi_grid,
)

_CASE = ORACLE_CASES / "num_lak_grid_equivalence"
_SNAPSHOTS = {
    "triangle": (
        _CASE / "ws_basetemp_test_lak_regular_and_irregular0_regular",
        _CASE / "ws_basetemp_test_lak_regular_and_irregular0_irregular",
    ),
    "voronoi": (
        _CASE / "ws_basetemp_test_lak_regular_and_irregular1_regular",
        _CASE / "ws_basetemp_test_lak_regular_and_irregular1_irregular",
    ),
    "regular_only": (_CASE / "ws_basetemp_test_lak_regular_grid_closes_i0", None),
}

_KIND_GRID = {"triangle": triangle_grid, "voronoi": voronoi_grid}


@dataclass(frozen=True)
class GridRun:
    """One leg of the cross-grid comparison (v2 grid_equivalence.py GridRunResult)."""

    label: str
    n_cells: int
    is_structured: bool
    n_lake_cells: int
    period_stages: tuple[float, ...]
    steady_exchange_m3_per_s: float
    max_budget_percent: float


def _run_leg(tmp_path: Path, name: str, grid=None, lake_cells=None) -> GridRun:
    case = PLEASANT
    model = pleasant_model(case, grid=grid, name=name, lake_cells=lake_cells)
    runtime = base_runtime()
    if grid is not None and grid.shape is None and grid.engine == "triangle":
        runtime["mf6_enable_xt3d"] = False  # the v2 triangle build ran plain NPF
    sim = solve_case(model, name, tmp_path / name, **runtime)
    store = MemoryStore()
    mf6.read(sim, store)
    assert "head" in store.fields
    stages = stage_per_period(sim, case.n_periods)
    budget_csv = sim.folder / f"{name}.lak.budget.csv"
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
    ), sim


@pytest.mark.transient
@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.fast
@pytest.mark.allow_subprocess
def test_lak_regular_grid_closes_its_budget(tmp_path: Path) -> None:
    case = PLEASANT
    regular, sim = _run_leg(tmp_path, "lakplsnt")
    budget_tol = GRID_EQUIVALENCE_TOLERANCES["triangle"]["budget"]

    assert regular.is_structured  # v2 test l. 66
    assert regular.n_cells == case.n_cells  # v2 test l. 67
    assert regular.n_lake_cells == len(case.lake_cells)  # v2 test l. 68
    assert len(regular.period_stages) == case.n_periods  # v2 test l. 69

    budget_limit = float(budget_tol["budget_percent_discrepancy"])
    assert regular.max_budget_percent <= budget_limit, (
        f"regular max_budget_percent={regular.max_budget_percent:.6g} > {budget_limit}"
    )  # v2 l. 71-75
    abacus_stage_max = case.abacus_rows[-1][0]
    for stage in regular.period_stages:
        assert case.bed_elevation_m < stage < abacus_stage_max  # v2 test l. 78-79

    snapshot, _ = _SNAPSHOTS["regular_only"]
    problems = compare_with_snapshot(
        snapshot, sim.folder, sim.native["heads"], heads_shape=(case.nlay, case.n_cells)
    )
    assert problems == [], f"oracle differences: {problems}"


@pytest.mark.transient
@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.fast
@pytest.mark.allow_subprocess
@pytest.mark.parametrize("kind", ["triangle", "voronoi"])
def test_lak_regular_and_irregular_grids_agree(kind: str, tmp_path: Path) -> None:
    case = PLEASANT
    tolerances = GRID_EQUIVALENCE_TOLERANCES[kind]
    grid = _KIND_GRID[kind](case)
    lake_cells = irregular_lake_cells(grid, case)
    regular, regular_sim = _run_leg(tmp_path / "regular", "lakplsnt")
    irregular, irregular_sim = _run_leg(
        tmp_path / "irregular", "lakplsnt_tri", grid=grid, lake_cells=lake_cells
    )

    # MESH (v2 test l. 103-109).
    assert not irregular.is_structured  # v2 test l. 103
    assert regular.is_structured  # v2 test l. 104
    assert irregular.n_cells > regular.n_cells, (
        f"irregular n_cells={irregular.n_cells} <= regular {regular.n_cells}"
    )  # v2 test l. 105
    min_cells = int(tolerances["mesh"]["min_irregular_lake_cells"])
    assert irregular.n_lake_cells >= min_cells, (
        f"n_irregular_lake_cells={irregular.n_lake_cells} < {min_cells}"
    )  # v2 l. 106
    n_periods = len(regular.period_stages)
    assert n_periods == case.n_periods  # v2 test l. 107
    assert len(irregular.period_stages) == n_periods  # v2 test l. 108

    # GRID INDEPENDENCE (v2 test l. 111-121). No metric recorder exists in the target, so
    # the asserts stay plain and carry the measured margin in their message.
    max_abs_stage_diff_m = max(
        abs(r - i) for r, i in zip(regular.period_stages, irregular.period_stages, strict=True)
    )
    stage_limit = float(tolerances["stage"]["max_abs_stage_diff_m"])
    assert max_abs_stage_diff_m <= stage_limit, (
        f"max_abs_stage_diff_m={max_abs_stage_diff_m:.6g} > {stage_limit}"
    )  # v2 l. 112-118
    reg = regular.steady_exchange_m3_per_s
    irr = irregular.steady_exchange_m3_per_s
    steady_exchange_rel_diff = abs(reg - irr) / abs(reg) if reg != 0.0 else abs(irr)
    exch_limit = float(tolerances["exchange"]["steady_exchange_rel_diff"])
    assert steady_exchange_rel_diff <= exch_limit, (
        f"steady_exchange_rel_diff={steady_exchange_rel_diff:.6g} "
        f"(regular {reg:.6g}, irregular {irr:.6g} m3/s) > {exch_limit}"
    )  # v2 l. 119-121

    # BUDGET (v2 test l. 123-133).
    budget_limit = float(tolerances["budget"]["budget_percent_discrepancy"])
    assert irregular.max_budget_percent <= budget_limit, (
        f"irregular max_budget_percent={irregular.max_budget_percent:.6g} > {budget_limit}"
    )  # v2 l. 124-130
    assert regular.max_budget_percent <= budget_limit, (
        f"regular max_budget_percent={regular.max_budget_percent:.6g} > {budget_limit}"
    )  # v2 test l. 131-133

    # Sanity: the lake stays wet and inside the abacus range on both grids (v2 l. 136-139).
    bed = case.bed_elevation_m
    abacus_stage_max = case.abacus_rows[-1][0]
    for stage in (*regular.period_stages, *irregular.period_stages):
        assert bed < stage < abacus_stage_max

    # The oracle: both legs against their v2 snapshots. Skipped when absent.
    snap_regular, snap_irregular = _SNAPSHOTS[kind]
    problems = compare_with_snapshot(
        snap_regular,
        regular_sim.folder,
        regular_sim.native["heads"],
        heads_shape=(case.nlay, case.n_cells),
    )
    problems += compare_with_snapshot(
        snap_irregular,
        irregular_sim.folder,
        irregular_sim.native["heads"],
        heads_shape=(case.nlay, grid.n_cells),
    )
    assert problems == [], f"oracle differences: {problems}"
