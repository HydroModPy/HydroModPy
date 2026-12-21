"""Transient multi-layer LAK validation (Plainfield Lakes abacus), ported from the v2.

v2: REF/tests/validation/numerical/transient/test_lak_pleasant_transient.py with
REF/validation_cases/numerical/transient/lak_pleasant_transient/ (runtime_lak.py,
comparison.py, geometry.py, tolerances.toml).

The target Model is built by hand in `lak_cases.pleasant_model` (one lake incised across
the top 2 layers of a 4-layer aquifer on the 15x15 quad grid) and solved with
`hydromodpy.solvers.solve(model, "modflow6", options, call)`. Every assertion keeps the
v2 numbers and metric; the comment gives the v2 line it comes from.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hydromodpy.solvers import mf6
from hydromodpy.store import MemoryStore

from .lak_cases import (
    GRID_EQUIVALENCE_TOLERANCES,
    ORACLE_CASES,
    PLEASANT,
    PLEASANT_TOLERANCES,
    base_runtime,
    budget_percent_per_period,
    compare_with_snapshot,
    pleasant_model,
    solve_case,
    stage_per_period,
)

_SNAPSHOT = ORACLE_CASES / "num_lak_pleasant" / "ws_basetemp_test_lak_pleasant_transient_ma0"


@pytest.mark.transient
@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.slow
@pytest.mark.allow_subprocess
def test_lak_pleasant_transient_matches_tolerances(tmp_path: Path) -> None:
    case = PLEASANT
    tolerances = PLEASANT_TOLERANCES

    model = pleasant_model(case)
    sim = solve_case(model, "lakplsnt", tmp_path, **base_runtime())
    store = MemoryStore()
    mf6.read(sim, store)
    assert "head" in store.fields

    # STRUCTURAL: the multi-layer CONNECTIONDATA spans both occupied layers
    # (v2 comparison.py build_structural_comparison).
    lake = model.lakes[0]
    kinds = [str(k).upper() for k in lake.conn_kind]
    horizontal_by_layer: dict[int, int] = {}
    for lay, kind in zip(lake.conn_layer, kinds, strict=True):
        if kind == "HORIZONTAL":
            horizontal_by_layer[int(lay)] = horizontal_by_layer.get(int(lay), 0) + 1
    structural = {
        "n_connections": int(lake.conn_layer.size),
        "n_vertical": kinds.count("VERTICAL"),
        "n_horizontal": sum(horizontal_by_layer.values()),
        "horizontal_by_layer": horizontal_by_layer,
        "occupied_layers": case.occupied_layers,
    }
    structural_tol = tolerances["structural"]
    assert structural["n_connections"] == int(structural_tol["n_connections"])  # v2 test l. 47
    assert structural["n_vertical"] == int(structural_tol["n_vertical"])  # v2 test l. 48
    assert structural["n_horizontal"] == int(structural_tol["n_horizontal"])  # v2 test l. 49
    assert structural["horizontal_by_layer"].get(0, 0) == int(
        structural_tol["horizontal_layer_0"]
    )  # v2 test l. 50-53
    assert structural["horizontal_by_layer"].get(1, 0) == int(
        structural_tol["horizontal_layer_1"]
    )  # v2 test l. 54-57
    assert structural["occupied_layers"] == int(structural_tol["occupied_layers"])  # v2 test l. 58
    spans = all(
        structural["horizontal_by_layer"].get(lay, 0) > 0
        for lay in range(structural["occupied_layers"])
    )
    assert spans  # v2 test l. 59

    # TRANSIENT: per-period stages and water-balance closure (v2 runtime_lak.run_hmp).
    period_stages = stage_per_period(sim, case.n_periods)
    period_percent = budget_percent_per_period(
        sim.folder / "lakplsnt.lak.budget.csv", case.n_periods
    )
    n_periods = len(period_stages)
    stage_swing_m = max(period_stages) - min(period_stages)
    max_budget_percent_discrepancy = max(abs(p) for p in period_percent)

    stage_tol = tolerances["stage"]
    budget_tol = tolerances["budget"]
    assert n_periods == case.n_periods  # v2 test l. 63
    assert stage_swing_m >= float(stage_tol["min_stage_swing_m"])  # v2 test l. 64
    assert max_budget_percent_discrepancy <= float(
        budget_tol["budget_percent_discrepancy"]
    )  # v2 l. 65

    bed = case.bed_elevation_m
    abacus_stage_max = case.abacus_rows[-1][0]
    for stage in period_stages:
        assert bed < stage < abacus_stage_max  # v2 test l. 70-71

    # The oracle: the target workspace against the v2 snapshot. Skipped when absent.
    problems = compare_with_snapshot(
        _SNAPSHOT, sim.folder, sim.native["heads"], heads_shape=(case.nlay, case.n_cells)
    )
    assert problems == [], f"oracle differences: {problems}"
