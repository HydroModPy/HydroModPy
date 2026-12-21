"""The restart chain of `projects/initial_restart`: a prior run, then a resumed run from its final state.

The resumed run's Model must receive the same prior state the v2 gave it: its start
heads equal the oracle `inputs|mf6|gwf6|ic|strt` of the resumed run, bit for bit. A
reference that names no run is refused, and a prior head that does not fit the cells
of this run is refused with the v2 wording. Skipped when the oracle snapshot or the
lot harness is missing.
"""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.config.load import load
from hydromodpy.config.schema import project_class
from hydromodpy.errors import ConfigError
from hydromodpy.model.initial import PriorState, RestartOptions, SpinupOptions, restart_heads
from hydromodpy.pipeline.run import model_of, run, solver_of

NOTES = Path("/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21")
ORACLE = NOTES / "oracle"
HARNESS = NOTES / "work" / "L04" / "shared"

CASE = "projects/initial_restart"


def oracle_ready(case: str) -> bool:
    """Whether the snapshot of the case and the harness are on disk."""
    parts = case.split("/")
    snapshot = ORACLE / "cases" / parts[0] / parts[1]
    return snapshot.is_dir() and (HARNESS / "oracle_run.py").is_file()


def load_case(case: str, scratch: Path):
    """(config, project file, raw data root) of an oracle case, `[spinup]` attached when the schema lacks the key."""
    sys.path.insert(0, str(HARNESS))
    import tomli_w
    from oracle_run import prepare, sources_of, strip

    path, doc, _gone, raw = prepare(case, scratch)
    if "spinup" in project_class().model_fields:
        return load(path), path, raw
    section = doc.pop("spinup", None)
    stripped = scratch / "project_without_spinup.toml"
    stripped.write_bytes(tomli_w.dumps(doc).encode())
    config = load(stripped)
    if section is not None:
        config = config.model_copy(update={"spinup": SpinupOptions.model_validate(section)})
    return config, path, raw


def call_and_project_of(case: str, path: Path, raw):
    from oracle_run import call_of, sources_of

    return call_of(path.parent, raw, sources_of(case)[0]), sources_of(case)[0]


def model_of_run(config, call, project):
    """The Model of a run, through the pipeline steps, as the lot harness builds it."""
    from hydromodpy.pipeline.data import data_of
    from hydromodpy.pipeline.mesh import mesh_of, structures_of
    from hydromodpy.pipeline.site import site_of

    backend, options = solver_of(config)
    site = site_of(config.geographic, config.data, call)
    step = data_of(config, site, call)
    structures = structures_of(config.mesh, config.flow, config.domain, step.loaded, site, project)
    grid = mesh_of(config.mesh, config.geographic, site, call, structures)
    return model_of(config, call, site, grid, backend, options, step)


def outcome(folder: Path) -> str:
    return json.loads((folder / "outcome.json").read_text())["status"]


def test_the_restart_chain_matches_the_v2_oracle(scratch):
    if not oracle_ready(CASE):
        pytest.skip(f"no oracle snapshot or harness for {CASE}")
    # the prior run, in the scratch, through the whole pipeline
    config, path, raw = load_case(f"{CASE}/prior", scratch)
    call, project = call_and_project_of(f"{CASE}/prior", path, raw)
    result = run(config, path.parent, call=call, config_text=path.read_text())
    assert outcome(result.folder) == "completed"
    assert (result.folder / "final_state" / "head").exists()

    # the resumed run, in the same scratch, so it sees runs/prior/fields.zarr
    snap = ORACLE / "cases" / CASE.split("/")[0] / CASE.split("/")[1] / "resumed"
    doc = tomllib.loads((snap / "config.toml").read_text())
    sys.path.insert(0, str(HARNESS))
    from oracle_run import strip

    strip(doc)
    doc.setdefault("simulation", {}).setdefault("results", {})["keep_solver_files"] = True
    import tomli_w

    resumed = scratch / "project_resumed.toml"
    resumed.write_bytes(tomli_w.dumps(doc).encode())
    config2 = load(resumed)
    call2, project2 = call_and_project_of(f"{CASE}/resumed", resumed, raw)

    model = model_of_run(config2, call2, project2)
    assert isinstance(model.initial, PriorState)
    strt = restart_heads(
        model.initial.head,
        top=np.asarray(model.column.top, dtype=float),
        shape=np.asarray(model.column.botm).shape,
    )
    oracle_strt = np.load(snap / "inputs.npz")["mf6|gwf6|ic|strt"]
    assert np.array_equal(strt, oracle_strt)

    result2 = run(config2, scratch, call=call2, config_text=resumed.read_text())
    assert outcome(result2.folder) == "completed"
    assert isinstance(result2.model.initial, PriorState)
    sys.path.insert(0, str(ORACLE))
    import compare

    rows = compare.compare(snap, result2.folder)
    bad = [
        row
        for row in rows
        if row.status not in ("ok", "missing")
        and not row.key.startswith("products/")
        and row.key != "tables/simulation"
    ]
    assert not bad, f"{len(bad)} rows differ, first: {bad[0].key} ({bad[0].status})"


def test_a_missing_prior_run_is_refused(scratch):
    from hydromodpy.pipeline.spinup import prior_state_of

    with pytest.raises(
        ConfigError, match="flow.restart_from = 'runs/nope/fields.zarr' names no field store"
    ):
        prior_state_of(RestartOptions(path="runs/nope/fields.zarr"), scratch)
    with pytest.raises(
        ConfigError, match="flow.restart_from = 'deadbeefcafe' names no field store"
    ):
        prior_state_of(RestartOptions(sim_id="deadbeefcafe"), scratch)
    with pytest.raises(ConfigError, match="no sealed run of this project has that sim_id"):
        prior_state_of(RestartOptions(sim_id="deadbeefcafe", path="runs/nope/fields.zarr"), scratch)


def test_a_mismatched_prior_head_shape_is_refused(scratch):
    if not oracle_ready(CASE):
        pytest.skip(f"no oracle snapshot or harness for {CASE}")
    config, path, raw = load_case(f"{CASE}/cold", scratch)
    call, project = call_and_project_of(f"{CASE}/cold", path, raw)

    import zarr

    from hydromodpy.runs.zarr_store import FINAL_STATE_SCHEMA

    fake = scratch / "runs" / "fake" / "final_state"  # prepare() wiped the scratch: make it after
    fake.mkdir(parents=True)
    group = zarr.open_group(str(fake), mode="w", zarr_format=3)
    group.attrs.update({"schema": FINAL_STATE_SCHEMA})
    group.create_array("head", data=np.zeros((2, 10)))
    group.create_array("lake_stage", data=np.zeros(0))
    config.flow.restart_from = RestartOptions(path="runs/fake")
    with pytest.raises(
        ValueError, match="restart_from: prior head shape \\(2, 10\\) does not match this run"
    ):
        model_of_run(config, call, project)
