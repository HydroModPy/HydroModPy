"""The initial state of a run from a prior run, and the cyclic spin-up loop.

`prior_state_of` resolves `[flow.restart_from]` (a run name, a sim id, or a field
store path) to the state that run left: its `final_state/` group when it has one, else
the last step of its `fields.zarr` store. The head comes back as (nlay, n) in float64
with NaN on inactive cells, and the lake stages keyed by lake id.

`spinup` runs the cyclic loop of `[spinup]`: the forcing of the run is repeated cycle
after cycle, each cycle after the first restarting from the store of the previous one,
until the head and the lake stages change by less than `tol_head` and `tol_stage`
between two cycles (`cycle_converged`), or `max_cycles` is reached.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np

from hydromodpy.call import Call
from hydromodpy.errors import ConfigError
from hydromodpy.model.initial import (
    PriorState,
    RestartOptions,
    SpinupOptions,
)
from hydromodpy.runs.index import sealed
from hydromodpy.runs.zarr_store import FINAL_STATE_SCHEMA
from hydromodpy.store import mask_sentinels

FIELDS_STORE = "fields.zarr"
FINAL_STATE = "final_state"
SPINUP_PREFIX = "spinup"  # the prefix of the run name of each spin-up cycle


@dataclass(frozen=True)
class SpinupCycle:
    """One spin-up cycle's run and its change from the previous cycle."""

    index: int
    folder: Path
    sim_id: str
    d_head: float | None
    d_stage: float | None


@dataclass(frozen=True)
class SpinupResult:
    """Outcome of a loop; `restart_from` is the store of the converged (or last) cycle."""

    converged: bool
    cycles: tuple[SpinupCycle, ...]
    restart_from: str


def read_prior_state(target: Path | str, *, lake_ids=(), sim_id: str | None = None) -> PriorState:
    """The state a run at `target` left: its `final_state/` in float64, else the last step of its store."""
    target = Path(target)
    run = target.parent if target.name in (FIELDS_STORE, FINAL_STATE) else target
    final = run / FINAL_STATE
    if final.is_dir():
        head, stages = _read_final_state(final, list(lake_ids))
        return PriorState(head, stages, path=str(final), sim_id=sim_id)
    store = target if target.name == FIELDS_STORE else run / FIELDS_STORE
    if not store.is_dir() and target.is_dir() and target.name != FINAL_STATE:
        store = target  # a bare zarr store with no run folder beside it
    if store.is_dir():
        return PriorState(_last_head(store), {}, path=str(store), sim_id=sim_id)
    raise ConfigError(
        f"{str(target)!r} holds neither a final_state/ nor a fields.zarr to read", code="E102"
    )


def prior_state_of(reference: RestartOptions, root: Path | str, lake_ids=()) -> PriorState:
    """The state `[flow.restart_from]` names, read from the run it resolves to under `root`."""
    target, sim_id = _resolve(reference, Path(root))
    return read_prior_state(target, lake_ids=lake_ids, sim_id=sim_id)


def cycle_delta(previous_head, head, previous_stages, stages) -> tuple[float, float | None]:
    """The (d_head, d_stage) changes between two cycles, both as a max absolute difference in m.

    `d_stage` is None when the cycles share no lake, so the loop cannot conclude on it.
    """
    before, after = np.asarray(previous_head, float), np.asarray(head, float)
    if before.shape != after.shape:
        raise ConfigError(
            f"spin-up: head shape changed between cycles ({before.shape} -> {after.shape}); "
            "the mesh is not stable across cycles."
        )
    diff = np.abs(after - before)
    d_head = float(np.nanmax(diff)) if np.isfinite(diff).any() else 0.0
    if not previous_stages and not stages:
        return d_head, 0.0
    shared = set(previous_stages) & set(stages)
    if not shared:
        return d_head, None
    return d_head, max(abs(float(stages[k]) - float(previous_stages[k])) for k in shared)


def cycle_converged(
    d_head: float | None, d_stage: float | None, *, tol_head: float, tol_stage: float
) -> bool:
    """Whether a cycle changed the state by strictly less than both tolerances.

    `d_stage` None, when the two cycles shared no lake, never converges; neither does a
    first cycle, whose deltas are None.
    """
    if d_head is None or d_stage is None:
        return False
    return d_head < tol_head and d_stage < tol_stage


def spinup(config, root: Path | str, call: Call | None = None) -> SpinupResult:
    """Run the cyclic spin-up loop of `[spinup]`.

    Each cycle after the first restarts from the previous cycle's store, and drops a
    `steady_state` initial condition, which would overwrite the restarted heads.
    Stops when a cycle's deltas fall below both tolerances (`cycle_converged`) or at
    `max_cycles`. The config given is read only: each cycle runs on its own copy, so
    two loops may share one config.
    """
    from hydromodpy.pipeline.run import run

    settings = config.spinup or SpinupOptions()
    root = Path(root)
    call = call or Call.local(root)
    flow = config.flow
    sim = config.simulation
    time = sim.time
    # a cycle only brings the heads to their regime, so the transports wait for the real run
    flow_only = [process for process in sim.process if process.kind == "flow"]
    windowed = bool(settings.window_start or settings.window_end)
    if windowed and time is None:
        raise ConfigError("[spinup] window_* needs a [simulation.time] section", code="E102")
    if windowed:
        window = {}
        if settings.window_start:
            window["start_datetime"] = datetime.fromisoformat(settings.window_start)
        if settings.window_end:
            window["end_datetime"] = datetime.fromisoformat(settings.window_end)
        time = time.model_copy(update=window)
    # the stored heads of a cycle are what the next one restarts from: write them exact
    persistence = sim.results.persistence.model_copy(update={"field_precision": "exact"})
    results = sim.results.model_copy(update={"persistence": persistence})
    lake_ids = [lid for lid, o in flow.sinks_sources.lakes.items() if o.enabled]
    ic_kind = next(iter(flow.ic.values())).kind if flow.ic else "top"
    cycles: list[SpinupCycle] = []
    previous_head: np.ndarray | None = None
    previous_stages: dict[str, float] = {}
    converged = False
    restart_from = ""
    for index in range(settings.max_cycles):
        cycle_flow = flow
        if index >= 1:
            ic = {} if ic_kind == "steady_state" else flow.ic
            cycle_flow = flow.model_copy(
                update={
                    "restart_from": RestartOptions(path=str(cycles[-1].folder / FIELDS_STORE)),
                    "ic": ic,
                }
            )
        cycle_config = config.model_copy(
            update={
                "simulation": sim.model_copy(
                    update={
                        "name": f"{SPINUP_PREFIX}_{index}",
                        "time": time,
                        "results": results,
                        "process": flow_only,
                    }
                ),
                "flow": cycle_flow,
            }
        )
        result = run(cycle_config, root, call=call)
        state = read_prior_state(result.folder, lake_ids=lake_ids)
        head, stages = state.head, dict(state.lake_stages)
        d_head = d_stage = None
        if previous_head is not None:
            d_head, d_stage = cycle_delta(previous_head, head, previous_stages, stages)
            converged = cycle_converged(
                d_head,
                d_stage,
                tol_head=float(settings.tol_head),
                tol_stage=float(settings.tol_stage),
            )
        cycles.append(SpinupCycle(index, result.folder, result.sim_id, d_head, d_stage))
        previous_head, previous_stages = head, stages
        restart_from = str(Path(result.folder) / FIELDS_STORE)
        if converged:
            break
    return SpinupResult(converged, tuple(cycles), restart_from)


# -- resolving a restart reference ---------------------------------------------------------


def _sealed_sim_id(run_dir: Path) -> str | None:
    """The sim_id the manifest of a sealed run records, None when it has none."""
    manifest = run_dir / "manifest.json"
    return None if not manifest.is_file() else json.loads(manifest.read_text()).get("sim_id")


def _version(pattern: re.Pattern, name: str) -> int:
    """The version number of a run folder name, 0 without a `_v<n>` suffix (run_v10 > run_v9)."""
    suffix = pattern.fullmatch(name).group(1)
    return int(suffix[2:]) if suffix else 0


def _run_by_reference(root: Path, text: str) -> Path | None:
    """The run folder a name or sim_id prefix names, the highest version when several match."""
    runs = root / "runs"
    if not runs.is_dir():
        return None
    pattern = re.compile(re.escape(text) + r"(_v\d+)?$")
    named = [p for p in runs.iterdir() if p.is_dir() and pattern.fullmatch(p.name)]
    if named:
        return max(named, key=lambda p: _version(pattern, p.name))
    if len(text) >= 8:
        matches = [r for r in sealed(root) if (s := _sealed_sim_id(r)) and s.startswith(text)]
        if len(matches) > 1:
            names = ", ".join(r.name for r in matches)
            raise ConfigError(f"flow.restart_from = {text!r} matches several runs: {names}.")
        return matches[0] if matches else None
    return None


def _resolve(reference: RestartOptions, root: Path) -> tuple[Path, str | None]:
    """The field store `reference` names and the sim_id of the run it leads to."""
    if reference.sim_id:
        run = _run_by_reference(root, reference.sim_id)
        if run is not None and (run / FIELDS_STORE).is_dir():
            return run / FIELDS_STORE, _sealed_sim_id(run) or reference.sim_id
    if reference.path:
        candidate = Path(reference.path).expanduser()
        candidate = candidate if candidate.is_absolute() else root / candidate
        if candidate.exists():
            return candidate, reference.sim_id
    given = " and ".join(repr(v) for v in (reference.sim_id, reference.path) if v)
    raise ConfigError(
        f"flow.restart_from names {given}, which is no run of {root / 'runs'} and no field "
        "store. Give the sim_id or the folder of a sealed run",
        code="E102",
    )


def _read_final_state(folder: Path, lake_ids: list[str]) -> tuple[np.ndarray, dict[str, float]]:
    """The head and lake stages a `final_state/` group holds, in float64."""
    import zarr

    group = zarr.open_group(str(folder), mode="r")
    schema = group.attrs.get("schema")
    if schema != FINAL_STATE_SCHEMA:
        raise ConfigError(
            f"{folder} has schema {schema!r}; this version reads {FINAL_STATE_SCHEMA!r}",
            code="E102",
        )
    head = mask_sentinels(np.asarray(group["head"][:], dtype=np.float64))
    stages: dict[str, float] = {}
    if "lake_stage" in group:
        values = np.asarray(group["lake_stage"][:], dtype=np.float64).reshape(-1)
        ids = [str(i) for i in group["lake_stage"].attrs.get("lake_ids", [])]
        if not ids and len(lake_ids) == len(values):
            ids = list(lake_ids)
        if len(ids) == len(values):
            stages = dict(zip(ids, map(float, values), strict=True))
    return head, stages


def _last_head(store: Path) -> np.ndarray:
    """The last step of the `head` field of a store, as (nlay, n), NaN on inactive cells."""
    import zarr

    group = zarr.open_group(str(store), mode="r")
    if "head" not in group:
        raise ConfigError(f"restart_from: no 'head' field in {str(store)!r}", code="E102")
    head = np.asarray(group["head"][-1], dtype=np.float64)
    return mask_sentinels(head.reshape(1, -1) if head.ndim == 1 else head)
