"""LAK ex-gwf-lak-p01 validation (Merritt & Konikow 2000, test 1), ported from the v2.

v2: REF/tests/validation/numerical/steady/test_lak_merritt_konikow_p01.py, with
REF/validation_cases/numerical/steady/lak_merritt_konikow_p01/ (runtime_lak.py, reference.py,
comparison.py, geometry.py, tolerances.toml) and REF/validation_cases/shared/lake_inputs.py.

The target Model is built by hand in `lak_cases.merritt_model` and solved with
`hydromodpy.solvers.solve(model, "modflow6", options, call)`; the pure flopy reference
(feet/days DIS + `get_lak_connections`) is test code ported as the v2 wrote it. Every
assertion keeps the v2 numbers and metric; the comment gives the v2 line it comes from.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from hydromodpy.solvers import mf6
from hydromodpy.store import MemoryStore

from .lak_cases import (
    CFD_TO_M3_PER_S,
    FEET_TO_M,
    MERRITT_P01,
    MERRITT_TOLERANCES,
    ORACLE_CASES,
    base_runtime,
    compare_with_snapshot,
    merritt_model,
    merritt_reference_simulation,
    read_lake_budget_csv,
    solve_case,
)

_SNAPSHOT = ORACLE_CASES / "num_lak_merritt" / "ws_basetemp_test_lak_p01_matches_reference0_hmp"


@pytest.mark.steady
@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.slow
@pytest.mark.allow_subprocess
def test_lak_p01_matches_reference_within_tolerances(tmp_path: Path) -> None:
    case = MERRITT_P01
    tolerances = MERRITT_TOLERANCES

    # The HMP side: target Model solved through hydromodpy.solvers (v2 comparison.py
    # run_lake_p01_scenario -> runtime_lak.run_hmp).
    model = merritt_model(case)
    sim = solve_case(model, "lakp01hmp", tmp_path / "hmp", **base_runtime())
    store = MemoryStore()
    mf6.read(sim, store)
    assert "head" in store.fields

    # The structural comparison: the home-grown CONNECTIONDATA of the built Lake
    # (v2 comparison.py build_structural_comparison -> runtime_lak.build_hmp_connectiondata).
    lake = model.lakes[0]
    kinds = [str(k).upper() for k in lake.conn_kind]
    n_connections = int(lake.conn_layer.size)
    n_vertical = kinds.count("VERTICAL")
    n_horizontal = kinds.count("HORIZONTAL")
    structural_tol = tolerances["structural"]
    assert n_connections == int(structural_tol["n_connections"])  # v2 test l. 50
    assert n_vertical == int(structural_tol["n_vertical"])  # v2 test l. 51
    assert n_horizontal == int(structural_tol["n_horizontal"])  # v2 test l. 52

    # The pure flopy reference, feet/days (v2 reference.py run_reference).
    reference_ws = tmp_path / "reference"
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
    assert n_connections == len(ref_conn)  # v2 test l. 54
    assert {"VERTICAL": n_vertical, "HORIZONTAL": n_horizontal} == ref_counts  # v2 test l. 55

    # The HMP run outputs (v2 runtime_lak.run_hmp): stage in m, budget csv in m3/s.
    hmp_stage_m = float(np.ravel(sim.native["gwf"].lak.output.stage().get_data())[-1])
    hmp_in, hmp_out, hmp_percent = read_lake_budget_csv(sim.folder / "lakp01hmp.lak.budget.csv")

    # NUMERICAL metrics on a common meters / m3-per-s basis (v2 comparison.py properties).
    reference_stage_m = reference_stage_ft * FEET_TO_M
    final_stage_abs_error_m = abs(hmp_stage_m - reference_stage_m)
    rmse_stage_m = final_stage_abs_error_m  # v2 comparison.py rmse_stage_m
    ref_gross = (ref_in + ref_out) * CFD_TO_M3_PER_S  # ft3/day -> m3/s (v2 _gross_exchange)
    hmp_gross = hmp_in + hmp_out
    lake_gwf_exchange_rel_err = abs(hmp_gross - ref_gross) / max(abs(ref_gross), 1.0e-12)
    max_budget_percent_discrepancy = max(abs(ref_percent), abs(hmp_percent))

    stage_tol = tolerances["stage"]
    exchange_tol = tolerances["exchange"]
    budget_tol = tolerances["budget"]
    assert final_stage_abs_error_m <= float(stage_tol["final_stage_abs_error_m"])  # v2 test l. 58
    assert rmse_stage_m <= float(stage_tol["rmse_stage_m"])  # v2 test l. 59
    assert lake_gwf_exchange_rel_err <= float(exchange_tol["lake_gwf_exchange_rel_err"])  # v2 l. 60
    assert max_budget_percent_discrepancy <= float(
        budget_tol["budget_percent_discrepancy"]
    )  # v2 l. 61

    bed = case.bed_elevation_m
    assert hmp_stage_m > bed  # v2 test l. 66
    assert reference_stage_m > bed  # v2 test l. 67

    # The oracle: the target workspace against the v2 snapshot (bit for bit for the
    # LAK/DISV/NPF/CHD packages, heads within 1e-9 relative). Skipped when absent.
    problems = compare_with_snapshot(
        _SNAPSHOT, sim.folder, sim.native["heads"], heads_shape=(case.nlay, case.nrow * case.ncol)
    )
    assert problems == [], f"oracle differences: {problems}"
