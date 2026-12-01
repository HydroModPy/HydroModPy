"""``flow/boussinesq`` runtime for the hillslope-interception benchmark."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from hydromodpy.mesh.io.bundle import load_catchment_mesh_bundle
from hydromodpy.model.flow import Flow
from hydromodpy.solver.boussinesq.boussinesq import Boussinesq
from validation_cases.analytical.steady.boussinesq_fixed_head_piecewise_k_1d.runtime_boussinesq import (
    _aggregate_triangle_history_to_structured_fields,
    _build_flow_config,
)
from validation_cases.analytical.steady.boussinesq_piecewise import mm_day_to_m_s
from validation_cases.shared.boussinesq_analytical_runtime import (
    boussinesq_bundle_model,
    boussinesq_variant_config_name,
    boussinesq_variant_flow_section,
    boussinesq_variant_options,
)
from validation_cases.shared.runtime import (
    ValidationRunResult,
    resolve_validation_results_dir,
    write_validation_fields_to_store,
)

CASE_ID = "boussinesq_hillslope_interception_1d"
NX = 40
NY = 3
LENGTH_X_M = 400.0
WIDTH_Y_M = 30.0
BOTTOM_ELEVATION_M = 0.0
TOE_ELEVATION_M = 5.0
TOPOGRAPHY_SLOPE_M_PER_M = 0.0125
EAST_HEAD_M = 5.0
RECHARGE_MM_DAY = 2.0
HYDRAULIC_CONDUCTIVITY_M_S = 1.0e-4
STORAGE_COEFFICIENT = 0.10


def _write_csv(path: Path, header: str, rows: list[str]) -> None:
    path.write_text(header + "\n" + "\n".join(rows) + "\n", encoding="utf-8")


def _topography_m(x_m):
    x = np.asarray(x_m, dtype=float)
    return TOE_ELEVATION_M + TOPOGRAPHY_SLOPE_M_PER_M * (LENGTH_X_M - x)


def _write_hillslope_strip_bundle(bundle_dir: Path) -> Path:
    bundle_dir.mkdir(parents=True, exist_ok=True)
    (bundle_dir / "mesh_2d.msh").write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n",
        encoding="utf-8",
    )
    (bundle_dir / "metadata.json").write_text(
        json.dumps(
            {
                "bundle_schema_version": "mesh_catchment_bundle_v1",
                "crs": "EPSG:2154",
                "files": {"mesh": "mesh_2d.msh"},
            },
            indent=2,
            ensure_ascii=True,
        )
        + "\n",
        encoding="utf-8",
    )
    (bundle_dir / "mesh_summary.json").write_text(
        json.dumps({"constraints_mode": "geology_only"}, indent=2, ensure_ascii=True) + "\n",
        encoding="utf-8",
    )

    dx = LENGTH_X_M / float(NX)
    dy = WIDTH_Y_M / float(NY)
    node_rows: list[str] = []
    node_xy: dict[int, tuple[float, float]] = {}
    node_top: dict[int, float] = {}
    for iy in range(NY + 1):
        for ix in range(NX + 1):
            node_id = iy * (NX + 1) + ix
            x_m = float(ix) * dx
            y_m = float(iy) * dy
            z_top = float(_topography_m(x_m))
            node_xy[node_id] = (x_m, y_m)
            node_top[node_id] = z_top
            node_rows.append(f"{node_id},{x_m:.6f},{y_m:.6f},{z_top:.6f},{BOTTOM_ELEVATION_M:.6f}")
    _write_csv(bundle_dir / "nodes.csv", "node_id,x,y,z_top,z_bottom", node_rows)

    triangle_area_m2 = 0.5 * dx * dy
    cell_rows: list[str] = []
    cell_geology_rows: list[str] = []
    edge_records: dict[tuple[int, int], dict[str, object]] = {}
    cell_id = 0
    geology_key = "zone_1"

    for iy in range(NY):
        for ix in range(NX):
            n00 = iy * (NX + 1) + ix
            n10 = n00 + 1
            n01 = n00 + (NX + 1)
            n11 = n01 + 1
            if (ix + iy) % 2 == 0:
                triangles = ((n00, n10, n11), (n00, n11, n01))
            else:
                triangles = ((n00, n10, n01), (n10, n11, n01))

            for triangle in triangles:
                triangle_points = np.asarray(
                    [node_xy[node_id] for node_id in triangle],
                    dtype=float,
                )
                centroid_x_m = float(np.mean(triangle_points[:, 0]))
                centroid_y_m = float(np.mean(triangle_points[:, 1]))
                top_values = np.asarray(
                    [node_top[node_id] for node_id in triangle],
                    dtype=float,
                )
                z_top_mean = float(np.mean(top_values))
                cell_rows.append(
                    ",".join(
                        [
                            str(cell_id),
                            "triangle",
                            str(triangle[0]),
                            str(triangle[1]),
                            str(triangle[2]),
                            "",
                            f"{centroid_x_m:.6f}",
                            f"{centroid_y_m:.6f}",
                            f"{triangle_area_m2:.6f}",
                            f"{z_top_mean:.6f}",
                            f"{z_top_mean:.6f}",
                            f"{BOTTOM_ELEVATION_M:.6f}",
                            f"{BOTTOM_ELEVATION_M:.6f}",
                            "1",
                            geology_key,
                            f"{HYDRAULIC_CONDUCTIVITY_M_S:.12g}",
                            f"{STORAGE_COEFFICIENT:.12g}",
                        ]
                    )
                )
                cell_geology_rows.append(f"{cell_id},{geology_key},1.0")

                for edge_nodes in (
                    (triangle[0], triangle[1]),
                    (triangle[1], triangle[2]),
                    (triangle[2], triangle[0]),
                ):
                    key = tuple(sorted((int(edge_nodes[0]), int(edge_nodes[1]))))
                    edge = edge_records.get(key)
                    if edge is None:
                        point_a = np.asarray(node_xy[key[0]], dtype=float)
                        point_b = np.asarray(node_xy[key[1]], dtype=float)
                        edge_records[key] = {
                            "node_a": key[0],
                            "node_b": key[1],
                            "cell_a": cell_id,
                            "cell_b": None,
                            "length_m": float(np.linalg.norm(point_b - point_a)),
                            "geology_a_key": geology_key,
                            "geology_b_key": "",
                        }
                    else:
                        edge["cell_b"] = cell_id
                        edge["geology_b_key"] = geology_key
                cell_id += 1

    _write_csv(
        bundle_dir / "cells.csv",
        "cell_id,geom_type,n0,n1,n2,n3,centroid_x,centroid_y,area_m2,z_top_centroid,z_top_mean,z_bottom_centroid,z_bottom_mean,geology_code,geology_key,hydraulic_conductivity_m_s,storage_coefficient",
        cell_rows,
    )
    _write_csv(
        bundle_dir / "cell_geology_fractions.csv",
        "cell_id,geology_key,fraction",
        cell_geology_rows,
    )

    edge_rows: list[str] = []
    for edge_id, edge in enumerate(edge_records.values()):
        cell_b = edge["cell_b"]
        edge_rows.append(
            ",".join(
                [
                    str(edge_id),
                    str(edge["node_a"]),
                    str(edge["node_b"]),
                    str(edge["cell_a"]),
                    "" if cell_b is None else str(cell_b),
                    f"{float(edge['length_m']):.6f}",
                    "boundary" if cell_b is None else "internal",
                    "false",
                    str(edge["geology_a_key"]),
                    str(edge["geology_b_key"]),
                ]
            )
        )
    _write_csv(
        bundle_dir / "edges.csv",
        "edge_id,node_a,node_b,cell_a,cell_b,length_m,edge_kind,is_river,geology_a_key,geology_b_key",
        edge_rows,
    )
    return bundle_dir


def run_boussinesq_hillslope_interception_case(
    *,
    caller_file: str | Path,
    timeout: int = 1800,
    public_solver_label: str = "boussinesq",
) -> ValidationRunResult:
    """Run the steady hillslope-interception benchmark for one Boussinesq variant."""
    del timeout

    out_path = resolve_validation_results_dir(
        test_file=caller_file,
        run_name=f"{CASE_ID}_{public_solver_label}",
    )
    bundle_dir = _write_hillslope_strip_bundle(out_path / "mesh_bundle")
    bundle = load_catchment_mesh_bundle(bundle_dir)
    simulations_folder = out_path / "results_simulations"
    simulations_folder.mkdir(parents=True, exist_ok=True)
    simulations_folder.mkdir(parents=True, exist_ok=True)

    flow = Flow(
        _build_flow_config(
            boussinesq_variant_flow_section(
                {
                    "flow_regime": "steady",
                    # A neutral start: the whole hillslope at the outlet head.
                    "ic": {"kind": "custom", "value": EAST_HEAD_M},
                    "sinks_sources": {
                        "recharge": {
                            "enabled": True,
                            "values": mm_day_to_m_s(RECHARGE_MM_DAY),
                            "first_clim": "mean",
                            "units": "m/s",
                        }
                    },
                    "bc": {
                        "east_side": {"enabled": True, "value": EAST_HEAD_M},
                    },
                },
                flow_regime="steady",
            ),
            case_dir=Path(__file__).resolve().parent,
            config_name=boussinesq_variant_config_name(public_solver_label),
        )
    )

    model = Boussinesq(
        mesh_bundle=bundle,
        model=boussinesq_bundle_model(flow),
        runtime=boussinesq_variant_options(
            flow_regime="steady",
            solver=public_solver_label,
            case_dir=Path(__file__).resolve().parent,
            config_name=boussinesq_variant_config_name(public_solver_label),
        ),
        model_folder=simulations_folder,
        model_name="flow_validation__boussinesq",
    )
    model.pre_processing()
    model._assert_supported_runtime_subset()
    if model.mesh is None:
        raise RuntimeError("Boussinesq mesh was not built for the hillslope-interception case.")

    model.state = model._build_initial_state()
    model.solve_stage = "initialized"

    if not bool(model._run_steady_runtime()):
        model.has_numerical_solution = False
        model.solve_stage = "failed"
        summary = model.runtime_summary
        raise RuntimeError(
            "Boussinesq hillslope-interception steady solve did not converge: "
            f"residual_inf={float(summary.get('steady_residual_norm_inf', np.inf)):.6g} "
            f"after {summary.get('steady_nonlinear_iterations')} iterations "
            f"({summary.get('steady_termination_reason')}), workspace={model.full_path}"
        )

    model.has_numerical_solution = True
    model.solve_stage = "solved"
    model.post_processing()
    field_series = _aggregate_triangle_history_to_structured_fields(model)

    model_ws = Path(model.full_path)
    postprocess_dir = model_ws / "_postprocess"
    particles_dir = postprocess_dir / "_particles"
    store, sim_id = write_validation_fields_to_store(
        out_path=out_path,
        fields=field_series,
        solver_name="boussinesq",
    )
    return ValidationRunResult(
        case_dir=Path(__file__).resolve().parent,
        solver_name=public_solver_label,
        out_path=out_path,
        model_ws=model_ws,
        postprocess_dir=postprocess_dir,
        particles_dir=particles_dir,
        run_returncode=0,
        run_stdout="",
        run_stderr="",
        store=store,
        sim_id=sim_id,
    )


__all__ = ["run_boussinesq_hillslope_interception_case"]
