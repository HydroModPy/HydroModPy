"""Transient lake incised in two layers of a four-layer aquifer (Plainfield Lake abacus).

The `Model` of `lak_cases.pleasant_model` on the 15x15 quad grid: connections per layer,
stage swing, stages inside the abacus range and closure of the lake budget.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.store import MemoryStore

from .lak_cases import (
    PLEASANT,
    PLEASANT_TOLERANCES,
    base_runtime,
    budget_percent_per_period,
    pleasant_model,
    solve_case,
    stage_per_period,
)


@pytest.mark.transient
@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.slow
@pytest.mark.allow_subprocess
def test_lak_pleasant_transient_matches_tolerances(scratch: Path) -> None:
    case = PLEASANT
    tolerances = PLEASANT_TOLERANCES

    model = pleasant_model(case)
    sim = solve_case(model, "lakplsnt", scratch, **base_runtime())
    store = MemoryStore()
    mf6.read(sim, store)
    assert "head" in store.fields

    # The connections span both occupied layers.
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
    assert structural["n_connections"] == int(structural_tol["n_connections"])
    assert structural["n_vertical"] == int(structural_tol["n_vertical"])
    assert structural["n_horizontal"] == int(structural_tol["n_horizontal"])
    assert structural["horizontal_by_layer"].get(0, 0) == int(structural_tol["horizontal_layer_0"])
    assert structural["horizontal_by_layer"].get(1, 0) == int(structural_tol["horizontal_layer_1"])
    assert structural["occupied_layers"] == int(structural_tol["occupied_layers"])
    spans = all(
        structural["horizontal_by_layer"].get(lay, 0) > 0
        for lay in range(structural["occupied_layers"])
    )
    assert spans

    # Stages and budget closure per period.
    period_stages = stage_per_period(sim, case.n_periods)
    period_percent = budget_percent_per_period(
        sim.folder / f"{sim.native['sim_name']}.lak.budget.csv", case.n_periods
    )
    n_periods = len(period_stages)
    stage_swing_m = max(period_stages) - min(period_stages)
    max_budget_percent_discrepancy = max(abs(p) for p in period_percent)

    stage_tol = tolerances["stage"]
    budget_tol = tolerances["budget"]
    assert n_periods == case.n_periods
    assert stage_swing_m >= float(stage_tol["min_stage_swing_m"])
    assert max_budget_percent_discrepancy <= float(budget_tol["budget_percent_discrepancy"])

    bed = case.bed_elevation_m
    abacus_stage_max = case.abacus_rows[-1][0]
    for stage in period_stages:
        assert bed < stage < abacus_stage_max
