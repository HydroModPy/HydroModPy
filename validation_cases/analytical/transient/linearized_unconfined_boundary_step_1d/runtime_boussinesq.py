"""PETSc ``flow/boussinesq`` runtime for the boundary-step transient validation case."""

from __future__ import annotations

from pathlib import Path

from validation_cases.analytical.transient.runtime_boussinesq_1d import (
    run_boussinesq_transient_uniform_strip_case,
)
from validation_cases.shared import load_case_metadata

CASE_DIR = Path(__file__).resolve().parent
CASE_ID = "lu_boundary_step_1d"
NX = 40
# Square cells (dx = dy = 2.5 m). On right triangles of unequal sides the
# two-point flux of the solver is not consistent and acts as a conductance
# error: with NY = 3 the recharge step ended 1.1e-2 m off, against 8e-4 m here.
NY = 4
LENGTH_X_M = 100.0
WIDTH_Y_M = 10.0


def run_boussinesq_linearized_unconfined_boundary_step_case(
    *,
    caller_file: str | Path,
    timeout: int = 1800,
    runtime_backend: str = "petsc",
    surface_interaction_model: str | None = "ts_vi_obstacle",
    public_solver_label: str = "boussinesq",
) -> object:
    """Run the boundary-step case through a PETSc VI Boussinesq backend."""
    metadata = load_case_metadata(CASE_DIR)
    reference_cfg = dict(metadata.get("reference", {}))
    output_cfg = dict(metadata.get("output", {}))
    time_cfg = dict(metadata.get("time", {}))

    base_head_m = float(reference_cfg["base_head_m"])
    reference_saturated_thickness_m = float(reference_cfg["reference_saturated_thickness_m"])
    nper = int(output_cfg["expected_periods"])
    dt_seconds = float(time_cfg["dt_seconds"])

    flow_section = {
        "flow_regime": "transient",
        "ic": {"kind": "custom", "value": base_head_m},
        "bc": {
            "west_side": {"enabled": True, "value": float(reference_cfg["west_head_m"])},
            "east_side": {"enabled": True, "value": base_head_m},
        },
    }
    boussinesq_settings: dict[str, object] = {"backend": str(runtime_backend)}
    if surface_interaction_model is not None:
        boussinesq_settings["surface_interaction_model"] = str(surface_interaction_model)
    if str(surface_interaction_model or "").strip().lower() == "ts_vi_obstacle":
        boussinesq_settings.update(
            {
                "ts_vi_steps_per_period": 4,
                "ts_vi_adapt": False,
                "ts_vi_type": "beuler",
                "ts_vi_snes_type": "vinewtonrsls",
            }
        )
    if str(surface_interaction_model or "").strip().lower() == "vi_obstacle":
        boussinesq_settings.update(
            {
                "vi_substeps_per_period": 4,
                "vi_substep_on_failure": False,
            }
        )

    return run_boussinesq_transient_uniform_strip_case(
        case_dir=CASE_DIR,
        case_id=CASE_ID,
        caller_file=caller_file,
        timeout=timeout,
        nx=NX,
        ny=NY,
        nper=nper,
        dt_seconds=dt_seconds,
        length_x_m=LENGTH_X_M,
        width_y_m=WIDTH_Y_M,
        z_top_m=base_head_m + reference_saturated_thickness_m,
        z_bottom_m=base_head_m - reference_saturated_thickness_m,
        hydraulic_conductivity_m_s=float(reference_cfg["hydraulic_conductivity_m_per_s"]),
        storage_coefficient=float(reference_cfg["specific_yield"]),
        flow_section=flow_section,
        boussinesq_settings=boussinesq_settings,
        plan_name="Boussinesq boundary-step validation",
        plan_description="Transient west-boundary head step on a 1D strip",
        public_solver_label=public_solver_label,
    )


__all__ = ["run_boussinesq_linearized_unconfined_boundary_step_case"]
