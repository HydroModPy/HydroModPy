"""The four transport chains of a small synthetic island, played through `run_file`.

Each chain is one TOML project: one flow process, then one transport process behind it
(MODFLOW 6 with GWT, MODFLOW-NWT with MT3DMS, MODFLOW 6 with PRT, MODFLOW-NWT with
MODPATH). The run must close, and its store must hold the results of the transport beside
those of the flow. The other tests play one run with two transports behind one flow, a run
whose solver files are dropped, a transport that fails in its run, a forced run whose
transport must see the same water as the flow, and a spin-up whose cycles run the flow
only.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import numpy as np
import pytest
import zarr

from hydromodpy.call import Bounds, Call, StopRequested, request_stop
from hydromodpy.config.load import load
from hydromodpy.errors import SolverError
from hydromodpy.pipeline.run import run_file
from hydromodpy.pipeline.spinup import spinup
from hydromodpy.solvers import TRANSPORTS, forcing, mt3dms, read, solve
from hydromodpy.store import MemoryStore

ISLAND = """export = []

[workflow]
mode = "simulation"

[site]
name = "island"

[geographic]
source_mode = "synthetic"

[geographic.synthetic]
case_id = "island"

[geographic.synthetic.grid]
length_x = 610.0
length_y = 610.0
nx = 31
ny = 31

[geographic.synthetic.topography]
kind = "radial_island"
base_elevation = -1.0
island_radius = 200.0
crest_elevation = 12.0

[domain.depth_model]
kind = "flat_substratum"
substratum_elevation = -5.0

[domain.layers]
nlay = 1

[data]
types = ["oceanic"]

[data.oceanic]
sources = [{ source = "constant", value = 0.0 }]

[flow]
flow_regime = "transient"
first_period_steady = false
param_list = ["K", "Sy", "Ss"]

[flow.param.K.field]
id = "K"
kind = "homogeneous"
unit = "m/s"
value = 5e-06

[flow.param.Sy.field]
id = "Sy"
kind = "homogeneous"
unit = "-"
value = 0.1

[flow.param.Ss.field]
id = "Ss"
kind = "homogeneous"
unit = "m-1"
value = 1e-05

[flow.bc.ocean]
enabled = true
id = "ocean"
value = 0.0
description = "ocean"
units = "m"
kind = "dirichlet"
data_value = false
application_domain = "top"

[flow.bc.drainage]
enabled = true
id = "drainage"
value = 0.0
description = "drain"
units = "m2/s"
kind = "drain"
data_value = false
application_domain = "top"

[flow.ic]

[flow.sinks_sources.recharge]
enabled = true
values = [1.0, 4.0, 2.0]

[transport]
{transport_section}

[simulation]
name = "{name}"

[simulation.time]
start_datetime = 2003-01-01 00:00:00
end_datetime = 2003-03-31 00:00:00
step_value = 1
step_unit = "month"
coverage_policy = "ignore"

{processes}
[simulation.results]
keep_solver_files = {keep}

[simulation.results.persistence]
field_precision = "exact"

[solver]

[display]
enabled = false

[observation]
{extra}"""

NPER = 3  # one monthly stress period from January to March 2003

CHAINS = {
    "gwt": {
        "flow": "modflow6",
        "transports": ["modflow6"],
        "section": '[transport.modflow6]\nspc_name = "NO3"\nsconc_input = 0.05\nporosity = 0.2\ndisp_long = 2.0\n',
        "arrays": ("concentration/NO3",),
        "solute": True,
    },
    "mt3dms": {
        "flow": "modflow_nwt",
        "transports": ["mt3dms"],
        "section": '[transport.mt3dms]\nspc_name = "NO3"\nsconc_input = 0.05\nporosity = 0.2\n',
        "arrays": ("concentration/NO3",),
        "solute": True,
    },
    "prt": {
        "flow": "modflow6",
        "transports": ["modflow6_prt"],
        "section": "[transport.modflow6_prt]\nporosity = 0.2\nmax_particles = 20\nstop_time = 30.0\n",
        "arrays": ("particles/x", "particles/y", "particles/z", "particles/time"),
        "solute": False,
    },
    "modpath": {
        "flow": "modflow_nwt",
        "transports": ["modpath"],
        "section": "[transport.modpath]\nporosity = 0.2\nsel_random = 20\n",
        "arrays": ("particles/x", "particles/y", "particles/z", "particles/time"),
        "solute": False,
    },
}
"""The four chains: the flow, the transports behind it, their [transport] section and store keys."""


def project_text(
    name: str,
    flow: str,
    transports: list[str],
    transport_section: str,
    keep: bool = True,
    extra: str = "",
) -> str:
    """The TOML of one island chain: one flow process, one transport process."""
    processes = f'[[simulation.process]]\nid = "flow_main"\nkind = "flow"\nsolvers = ["{flow}"]\n\n'
    solvers = ", ".join(f'"{t}"' for t in transports)
    processes += f'[[simulation.process]]\nid = "tr"\nkind = "transport"\nsolvers = [{solvers}]\n\n'
    text = ISLAND
    for key, value in (
        ("transport_section", transport_section),
        ("name", name),
        ("processes", processes),
        ("keep", str(keep).lower()),
        ("extra", extra),
    ):
        text = text.replace("{" + key + "}", value)
    return text


def write_project(scratch: Path, text: str) -> Path:
    project = scratch / "project.toml"
    project.write_text(text, encoding="utf-8")
    return project


def store_arrays(folder: Path) -> set[str]:
    """Every array key of fields.zarr, nested ones included."""
    group = zarr.open_group(str(folder / "fields.zarr"), mode="r")
    keys = set(group.array_keys())
    for name in list(group.group_keys()):
        keys |= {f"{name}/{k}" for k in group[name].array_keys()}
    return keys


def solute_rows(folder: Path):
    """The solute rows of mass_balance.parquet."""
    import pandas as pd

    balance = pd.read_parquet(folder / "tables.parquet" / "mass_balance.parquet")
    return balance[balance["quantity"] == "solute"].reset_index(drop=True)


@pytest.mark.parametrize("chain", sorted(CHAINS))
def test_a_transport_chain_runs_end_to_end_and_stores_beside_the_flow(chain, scratch):
    spec = CHAINS[chain]
    project = write_project(
        scratch, project_text(chain, spec["flow"], spec["transports"], spec["section"])
    )
    result = run_file(project)
    outcome = json.loads((result.folder / "outcome.json").read_text())
    assert outcome["status"] == "completed"
    assert len(result.transports) == 1

    arrays = store_arrays(result.folder)
    assert "head" in arrays  # the results of the flow
    for key in spec["arrays"]:
        assert key in arrays, f"{sorted(arrays)} holds no {key}"
    if spec["solute"]:
        solute = solute_rows(result.folder)
        assert len(solute) == NPER  # one solute budget per stress period
        assert (solute["total_in"].to_numpy() > 0.0).all()

    # the Sims of the result are read again from the run folder, where their files moved
    again = MemoryStore(precision="exact")
    for sim in (result.sim, *result.transports):
        read(sim, again)
    stored = zarr.open_group(str(result.folder / "fields.zarr"), mode="r")
    for key in spec["arrays"]:
        name = key.replace("particles/", "particle_")
        np.testing.assert_array_equal(np.asarray(again.fields[name]), np.asarray(stored[key]))


def test_keep_solver_files_false_leaves_no_solver_folder(scratch):
    spec = CHAINS["gwt"]
    project = write_project(
        scratch,
        project_text("nokeep", spec["flow"], spec["transports"], spec["section"], keep=False),
    )
    result = run_file(project)
    assert json.loads((result.folder / "outcome.json").read_text())["status"] == "completed"
    assert not (result.folder / "solver").exists()
    arrays = store_arrays(result.folder)
    assert {"head", "concentration/NO3"} <= arrays  # the store keeps the results


def test_one_run_carries_two_transports_behind_one_flow(scratch):
    """The transport process names the GWT and the PRT solvers; both read the same flow."""
    section = CHAINS["gwt"]["section"] + "\n" + CHAINS["prt"]["section"]
    project = write_project(
        scratch,
        project_text("two", "modflow6", ["modflow6", "modflow6_prt"], section),
    )
    result = run_file(project)
    assert json.loads((result.folder / "outcome.json").read_text())["status"] == "completed"
    assert len(result.transports) == 2
    arrays = store_arrays(result.folder)
    assert {"concentration/NO3", "particles/x"} <= arrays


def test_a_transport_that_fails_leaves_the_run_failed_with_its_listing(scratch, monkeypatch):
    """One transport step per period is not enough for MT3D-USGS, which stops early."""
    monkeypatch.setattr(mt3dms, "MAX_TRANSPORT_STEPS", 1)
    spec = CHAINS["mt3dms"]
    text = project_text("failing", spec["flow"], spec["transports"], spec["section"])
    with pytest.raises(SolverError) as caught:
        run_file(write_project(scratch, text))
    assert caught.value.code == "E401"
    run = next((scratch / "runs").iterdir())
    outcome = json.loads((run / "outcome.json").read_text())
    assert outcome["status"] == "failed"
    assert "E401" in (outcome["error"] or "")
    # the failed run keeps its solver folders, the listing of the transport says why
    assert any("MXSTRN" in path.read_text() for path in (run / "solver").rglob("*.list"))


def test_a_forced_run_gives_the_transport_the_same_water_as_the_flow(scratch):
    """The GWT transport replays the recorded forcing: its drain outflow is the flow's one.

    The island drains at its rim, so the water that leaves by the drain is the one that
    carries the solute. The drain outflow of the solve inside the transport folder must be
    the one of the flow run, step by step.
    """
    spec = CHAINS["gwt"]
    project = write_project(
        scratch, project_text("forced", spec["flow"], spec["transports"], spec["section"])
    )
    steps_seen = []

    def stronger_recharge(step):
        steps_seen.append(step.time)
        return {"recharge": 2.0e-8}  # m/s, whatever the model says

    result = run_file(project, forcing=stronger_recharge)
    assert len(steps_seen) == NPER  # the function saw each stress period
    assert (result.folder / "applied_forcing.npz").is_file()

    import flopy

    def drain_out_per_step(listing: Path) -> np.ndarray:
        steps = flopy.utils.Mf6ListBudget(str(listing)).get_budget()[0]
        return np.asarray(steps["DRN_OUT"], dtype=float)

    solver = result.folder / "solver"
    flow_listing = solver / "forced" / "forced.lst"
    transport_folder = next(p for p in solver.iterdir() if p.name.endswith("_gwt"))
    transport_listing = transport_folder / "forced.lst"
    flow_drain = drain_out_per_step(flow_listing)
    transport_drain = drain_out_per_step(transport_listing)
    assert flow_drain.shape == transport_drain.shape == (NPER,)
    assert flow_drain[0] > 0.0  # the drain really takes water on the first period
    np.testing.assert_allclose(transport_drain, flow_drain, rtol=1e-6)


def test_a_forced_run_that_fails_keeps_what_was_applied(scratch):
    spec = CHAINS["gwt"]
    text = project_text("broken", spec["flow"], spec["transports"], spec["section"])

    def fails_at_the_second_period(step):
        if step.period == 1:
            raise RuntimeError("no value for this period")
        return {"recharge": 2.0e-8}

    with pytest.raises(Exception, match="no value for this period"):
        run_file(write_project(scratch, text), forcing=fails_at_the_second_period)
    (run,) = (scratch / "runs").iterdir()
    assert json.loads((run / "outcome.json").read_text())["status"] == "failed"
    assert len(forcing.read_record(run / "applied_forcing.npz")) == 1


@pytest.mark.parametrize("name", ["modflow6", "modflow6_prt"])
def test_a_transport_obeys_its_own_call(name, scratch):
    """The time limit and the stop flag of the transport bound its solve, not those of the flow."""
    spec = CHAINS["gwt"]
    text = project_text("calls", spec["flow"], spec["transports"], spec["section"])
    result = run_file(write_project(scratch, text))
    options = TRANSPORTS[name].Options(porosity=0.2)

    def follow(call):
        return solve(result.model, name, options, call, upstream=(result.sim,))

    short = dataclasses.replace(Call.local(scratch), bounds=Bounds(seconds=1e-6))
    with pytest.raises(SolverError) as caught:
        follow(short)
    assert caught.value.code == "E402"
    flag = request_stop(scratch, "2003-01-01T00:00:00Z", "node1")
    stopped = dataclasses.replace(Call.local(scratch), stop_flag=flag)
    with pytest.raises(StopRequested):
        follow(stopped)


def test_a_spinup_with_a_transport_runs_the_flow_only_in_its_cycles(scratch):
    """Each spin-up cycle solves the flow alone; the transport waits for the real run."""
    spec = CHAINS["gwt"]
    extra = "\n[spinup]\nmax_cycles = 2\ntol_head = 0.5\ntol_stage = 0.5\n"
    project = write_project(
        scratch,
        project_text("spin", spec["flow"], spec["transports"], spec["section"], extra=extra),
    )
    result = spinup(load(project), scratch)
    assert len(result.cycles) == 2  # max_cycles reached, each cycle a run of its own
    for cycle in result.cycles:
        assert json.loads((cycle.folder / "outcome.json").read_text())["status"] == "completed"
        arrays = store_arrays(cycle.folder)
        assert "head" in arrays
        assert "concentration/NO3" not in arrays  # no transport ran in a cycle
