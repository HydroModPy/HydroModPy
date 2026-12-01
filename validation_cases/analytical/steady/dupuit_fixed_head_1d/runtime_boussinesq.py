"""Local ``flow/boussinesq`` runtime for the steady Dupuit fixed-head case."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from validation_cases.shared import load_case_metadata
from validation_cases.shared.boussinesq_uniform_strip import (
    run_boussinesq_uniform_strip_case,
)

CASE_DIR = Path(__file__).resolve().parent
CASE_ID = "dupuit_fixed_head_1d"
NX = 40
NY = 5
LENGTH_X_M = 400.0
WIDTH_Y_M = 50.0


def run_boussinesq_dupuit_fixed_head_case(
    *,
    caller_file: str | Path,
    timeout: int = 1800,
    runtime_backend: str = "petsc",
    surface_interaction_model: str | None = "vi_obstacle",
    public_solver_label: str = "boussinesq",
) -> object:
    """Run the steady Dupuit fixed-head case through the PETSc Boussinesq backend."""
    metadata = load_case_metadata(CASE_DIR)
    reference_cfg = dict(metadata.get("reference", {}))
    aquifer_thickness_m = float(reference_cfg["aquifer_thickness_m"])
    west_head_m = float(reference_cfg["west_head"])
    east_head_m = float(reference_cfg["east_head"])
    surface_model = (
        None
        if surface_interaction_model is None
        else str(surface_interaction_model).strip().lower()
    )
    use_ts_vi = (
        str(runtime_backend).strip().lower() == "petsc" and surface_model == "ts_vi_obstacle"
    )

    flow_section = {
        "flow_regime": "transient" if use_ts_vi else "steady",
        "ic": {"kind": "custom", "value": 0.5 * (west_head_m + east_head_m)},
        "bc": {
            "west_side": {"enabled": True, "value": west_head_m},
            "east_side": {"enabled": True, "value": east_head_m},
        },
    }
    boussinesq_settings: dict[str, object] = {"backend": str(runtime_backend)}
    if surface_interaction_model is not None:
        boussinesq_settings["surface_interaction_model"] = str(surface_interaction_model)
    if use_ts_vi:
        boussinesq_settings.update(
            {
                "ts_vi_steps_per_period": 4,
                "ts_vi_adapt": False,
                "ts_vi_type": "beuler",
                "ts_vi_snes_type": "vinewtonrsls",
            }
        )

    result = run_boussinesq_uniform_strip_case(
        case_dir=CASE_DIR,
        case_id=CASE_ID,
        caller_file=caller_file,
        timeout=timeout,
        nx=NX,
        ny=NY,
        length_x_m=LENGTH_X_M,
        width_y_m=WIDTH_Y_M,
        z_top_m=aquifer_thickness_m,
        z_bottom_m=0.0,
        hydraulic_conductivity_m_s=float(reference_cfg["hydraulic_conductivity_m_per_s"]),
        storage_coefficient=0.1,
        flow_section=flow_section,
        boussinesq_settings=boussinesq_settings,
        plan_name="Boussinesq Dupuit fixed-head validation",
        plan_description=(
            "Pseudo-transient TS VI 1D strip converging to fixed west/east heads"
            if use_ts_vi
            else "Steady 1D strip with fixed west/east heads"
        ),
        flow_regime="transient" if use_ts_vi else "steady",
        nper=1 if use_ts_vi else None,
        dt_seconds=1.0e8 if use_ts_vi else None,
        export_initial_state=False if use_ts_vi else None,
        public_solver_label=public_solver_label,
    )
    return replace(result, solver_name=str(public_solver_label or "boussinesq"))


__all__ = ["run_boussinesq_dupuit_fixed_head_case"]
