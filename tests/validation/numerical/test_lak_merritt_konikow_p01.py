"""Steady lake on a vertical-walled footprint, ex-gwf-lak-p01 (Merritt and Konikow, 2000).

The `Model` of `lak_cases.merritt_model`, in SI, is compared with a plain flopy model of the
same case in feet and days: connections, final stage and lake-aquifer exchange.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.store import MemoryStore

from .lak_cases import (
    CFD_TO_M3_PER_S,
    FEET_TO_M,
    MERRITT_P01,
    MERRITT_TOLERANCES,
    base_runtime,
    merritt_model,
    merritt_reference_simulation,
    read_lake_budget_csv,
    solve_case,
)


@pytest.mark.steady
@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.slow
@pytest.mark.allow_subprocess
def test_lak_p01_matches_reference_within_tolerances(scratch: Path) -> None:
    case = MERRITT_P01
    tolerances = MERRITT_TOLERANCES

    # The HydroModPy side.
    model = merritt_model(case)
    sim = solve_case(model, "lakp01hmp", scratch / "hmp", **base_runtime())
    store = MemoryStore()
    mf6.read(sim, store)
    assert "head" in store.fields

    # The connections of the built Lake.
    lake = model.lakes[0]
    kinds = [str(k).upper() for k in lake.conn_kind]
    n_connections = int(lake.conn_layer.size)
    n_vertical = kinds.count("VERTICAL")
    n_horizontal = kinds.count("HORIZONTAL")
    structural_tol = tolerances["structural"]
    assert n_connections == int(structural_tol["n_connections"])
    assert n_vertical == int(structural_tol["n_vertical"])
    assert n_horizontal == int(structural_tol["n_horizontal"])

    # The plain flopy reference, feet and days.
    reference_ws = scratch / "reference"
    reference_ws.mkdir(parents=True)
    ref_sim, ref_gwf, ref_conn = merritt_reference_simulation(reference_ws, case)
    ref_sim.write_simulation(silent=True)
    success, _buff = ref_sim.run_simulation(silent=True)
    assert success, "the reference LAK run did not converge"
    reference_stage_ft = float(np.ravel(ref_gwf.lak.output.stage().get_data())[-1])
    ref_in, ref_out, ref_percent = read_lake_budget_csv(reference_ws / "lakp01ref.lak.budget.csv")
    ref_counts = {}
    for row in ref_conn:
        ref_counts[str(row[3]).upper()] = ref_counts.get(str(row[3]).upper(), 0) + 1
    assert n_connections == len(ref_conn)
    assert {"VERTICAL": n_vertical, "HORIZONTAL": n_horizontal} == ref_counts

    # Stage and exchange on a common basis, m and m3/s.
    hmp_stage_m = float(np.ravel(sim.native["gwf"].lak.output.stage().get_data())[-1])
    hmp_in, hmp_out, hmp_percent = read_lake_budget_csv(
        sim.folder / f"{sim.native['sim_name']}.lak.budget.csv"
    )
    reference_stage_m = reference_stage_ft * FEET_TO_M
    final_stage_abs_error_m = abs(hmp_stage_m - reference_stage_m)
    rmse_stage_m = final_stage_abs_error_m
    ref_gross = (ref_in + ref_out) * CFD_TO_M3_PER_S  # ft3/day -> m3/s
    hmp_gross = hmp_in + hmp_out
    lake_gwf_exchange_rel_err = abs(hmp_gross - ref_gross) / max(abs(ref_gross), 1.0e-12)
    max_budget_percent_discrepancy = max(abs(ref_percent), abs(hmp_percent))

    stage_tol = tolerances["stage"]
    exchange_tol = tolerances["exchange"]
    budget_tol = tolerances["budget"]
    assert final_stage_abs_error_m <= float(stage_tol["final_stage_abs_error_m"])
    assert rmse_stage_m <= float(stage_tol["rmse_stage_m"])
    assert lake_gwf_exchange_rel_err <= float(exchange_tol["lake_gwf_exchange_rel_err"])
    assert max_budget_percent_discrepancy <= float(budget_tol["budget_percent_discrepancy"])

    bed = case.bed_elevation_m
    assert hmp_stage_m > bed
    assert reference_stage_m > bed
