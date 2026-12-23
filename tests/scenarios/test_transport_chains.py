"""The four transport chains of a small synthetic island, played through `run`.

Each chain is one TOML project: one flow solver, then one transport behind it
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

from hydromodpy.call import Bounds, Call, StopRequested, request_stop
from hydromodpy.config.load import load
from hydromodpy.errors import SolverError
from hydromodpy.pipeline.prepare import prepare, solver_of
from hydromodpy.pipeline.run import run
from hydromodpy.pipeline.spinup import spinup
from hydromodpy.solvers import TRANSPORTS, forcing, read, solve
from hydromodpy.store import MemoryStore

ISLAND = """
[run]
name = "{name}"
start = 2003-01-01
end = 2003-03-31
step = "1 month"
regime = "transient"
first_period = "transient"
outside_record = "ignore"
precision = "exact"
keep_solver_files = {keep}
{extra}
[site]
name = "island"

[site.synthetic]
size = [610.0, 610.0]
cells = [31, 31]
corner = [0.0, 0.0]
shape = "radial_island"
base_elevation = -1.0
island_radius = 200.0
crest_elevation = 12.0

[data]
sea_level = { sources = [{ source = "constant", value = 0.0 }] }

[model]
bottom = -5.0
K = 5e-06
Sy = 0.1
Ss = 1e-05
drain = {}
recharge = { values = [1.0, 4.0, 2.0], unit = "mm/day" }

[model.boundaries]
ocean = { level = "mean" }

[solver]
name = "{flow}"

{transport_section}"""

NPER = 3  # one monthly stress period from January to March 2003

CHAINS = {
    "gwt": {
        "flow": "modflow6",
        "section": '[transport.NO3]\nsolver = "modflow6_gwt"\nrecharge_concentration = 0.05\nporosity = 0.2\ndisp_long = 2.0\n',
        "arrays": ("concentration_no3",),
        "tracks": False,
        "solute": "NO3",
    },
    "mt3dms": {
        "flow": "modflow_nwt",
        "section": '[transport.NO3]\nsolver = "mt3dms"\nrecharge_concentration = 0.05\nporosity = 0.2\n',
        "arrays": ("concentration_no3",),
        "tracks": False,
        "solute": "NO3",
    },
    "prt": {
        "flow": "modflow6",
        "section": '[transport.particles]\nsolver = "modflow6_prt"\nporosity = 0.2\nmax_particles = 20\nstop_time = "30 days"\n',
        "arrays": (),
        "tracks": True,
        "solute": None,
    },
    "modpath": {
        "flow": "modflow_nwt",
        "section": '[transport.particles]\nsolver = "modpath"\nporosity = 0.2\ndraw = 20\n',
        "arrays": (),
        "tracks": True,
        "solute": None,
    },
}
"""The four chains: the flow, the [transport] section behind it and the store keys."""


def project_text(
    name: str, flow: str, transport_section: str, keep: bool = True, extra: str = ""
) -> str:
    """The TOML of one island chain."""
    text = ISLAND
    for key, value in (
        ("transport_section", transport_section),
        ("name", name),
        ("flow", flow),
        ("keep", str(keep).lower()),
        ("extra", extra),
    ):
        text = text.replace("{" + key + "}", value)
    return text


def write_project(scratch: Path, text: str) -> Path:
    project = scratch / "project.toml"
    project.write_text(text, encoding="utf-8")
    return project


def chain_project(scratch: Path, chain: str, name: str, **kwargs):
    spec = CHAINS[chain]
    text = project_text(name, spec["flow"], spec["section"], **kwargs)
    return load(write_project(scratch, text))


def solved(project, call: Call):
    """The Model, the flow Sim and the transport Sims of a project, solved outside a run."""
    prepared = prepare(project, call)
    model, call = prepared.model, prepared.call
    flow = solve(model, *solver_of(prepared.project), call)
    transports = [
        solve(model, options.solver, options, call, upstream=(flow,), label=label)
        for label, options in prepared.project.transport.items()
    ]
    return model, flow, transports


def solute_rows(done, solute: str = "NO3"):
    """The solute rows of mass_balance.parquet."""
    balance = done.table("mass_balance")
    return balance[balance["quantity"] == solute].reset_index(drop=True)


@pytest.mark.parametrize("chain", sorted(CHAINS))
def test_a_transport_chain_runs_end_to_end_and_stores_beside_the_flow(chain, scratch):
    spec = CHAINS[chain]
    project = chain_project(scratch, chain, chain)
    done = run(project)
    assert done.status == "completed"
    assert len({p.name for p in (done.path / "solver").iterdir()} - {"model"}) == 1

    stored = done.dataset()
    assert "head" in stored  # the results of the flow
    for key in spec["arrays"]:
        assert key in stored, f"{sorted(stored)} holds no {key}"
    if spec["solute"]:
        solute = solute_rows(done, spec["solute"])
        assert len(solute) == NPER  # one solute budget per stress period
        assert (solute["total_in"].to_numpy() > 0.0).all()

    # the same project solved outside a run gives the store what the run holds
    again = MemoryStore(precision="exact")
    _, flow, transports = solved(project, Call.local(scratch / "again"))
    assert len(transports) == 1
    for sim in (flow, *transports):
        read(sim, again)
    for key in spec["arrays"]:
        np.testing.assert_array_equal(np.asarray(again.fields[key]), stored[key].values)
    if spec["tracks"]:
        tracks = done.table("particle_tracks")
        assert len(tracks) == len(again.tables["particle_tracks"])
        np.testing.assert_array_equal(
            tracks["x"].to_numpy(), again.tables["particle_tracks"]["x"].to_numpy()
        )


def test_keep_solver_files_false_leaves_no_solver_folder(scratch):
    done = run(chain_project(scratch, "gwt", "nokeep", keep=False))
    assert done.status == "completed"
    assert not (done.path / "solver").exists()
    assert {"head", "concentration_no3"} <= set(done.dataset())  # the store keeps the results


def test_one_run_carries_two_transports_behind_one_flow(scratch):
    """The project names a GWT and a PRT transport; both read the same flow."""
    section = CHAINS["gwt"]["section"] + "\n" + CHAINS["prt"]["section"]
    project = write_project(scratch, project_text("two", "modflow6", section))
    done = run(load(project))
    assert done.status == "completed"
    assert len({p.name for p in (done.path / "solver").iterdir()} - {"model"}) == 2
    assert "concentration_no3" in done.dataset()
    assert (done.path / "tables" / "particle_tracks.parquet").is_file()


def test_a_transport_that_fails_leaves_the_run_failed_with_its_listing(scratch):
    """One transport step per period is not enough for MT3D-USGS, which stops early."""
    section = CHAINS["mt3dms"]["section"] + "\n[transport.NO3.time_steps]\nmost = 1\n"
    project = write_project(scratch, project_text("failing", "modflow_nwt", section))
    with pytest.raises(SolverError) as caught:
        run(load(project))
    assert caught.value.code == "E401"
    folder = next((scratch / "runs").iterdir())
    outcome = json.loads((folder / "outcome.json").read_text())
    assert outcome["status"] == "failed"
    assert "E401" in str(outcome["error"] or "")
    # the failed run keeps its solver folders, the listing of the transport says why
    assert any("MXSTRN" in path.read_text() for path in (folder / "solver").rglob("*.list"))


def test_a_forced_run_gives_the_transport_the_same_water_as_the_flow(scratch):
    """The GWT transport replays the recorded forcing: its drain outflow is the flow's one.

    The island drains at its rim, so the water that leaves by the drain is the one that
    carries the solute. The drain outflow of the solve inside the transport folder must be
    the one of the flow run, step by step.
    """
    project = chain_project(scratch, "gwt", "forced")
    steps_seen = []

    def stronger_recharge(step):
        steps_seen.append(step.time)
        return {"recharge": 2.0e-8}  # m/s, whatever the model says

    done = run(project, forcing=stronger_recharge)
    assert len(steps_seen) == NPER  # the function saw each stress period
    assert (done.path / "applied_forcing.npz").is_file()

    import flopy

    def drain_out_per_step(listing: Path) -> np.ndarray:
        steps = flopy.utils.Mf6ListBudget(str(listing)).get_budget()[0]
        return np.asarray(steps["DRN_OUT"], dtype=float)

    solver = done.path / "solver"
    flow_listing = solver / "model" / "model.lst"
    transport_folder = next(p for p in solver.iterdir() if p.name != "model")
    transport_listing = transport_folder / "model.lst"
    flow_drain = drain_out_per_step(flow_listing)
    transport_drain = drain_out_per_step(transport_listing)
    assert flow_drain.shape == transport_drain.shape == (NPER,)
    assert flow_drain[0] > 0.0  # the drain really takes water on the first period
    np.testing.assert_allclose(transport_drain, flow_drain, rtol=1e-6)


def test_a_forced_run_that_fails_keeps_what_was_applied(scratch):
    def fails_at_the_second_period(step):
        if step.period == 1:
            raise RuntimeError("no value for this period")
        return {"recharge": 2.0e-8}

    with pytest.raises(Exception, match="no value for this period"):
        run(chain_project(scratch, "gwt", "broken"), forcing=fails_at_the_second_period)
    (folder,) = (scratch / "runs").iterdir()
    assert json.loads((folder / "outcome.json").read_text())["status"] == "failed"
    assert len(forcing.read_record(folder / "applied_forcing.npz")) == 1


@pytest.mark.parametrize("name", ["modflow6_gwt", "modflow6_prt"])
def test_a_transport_obeys_its_own_call(name, scratch):
    """The time limit and the stop flag of the transport bound its solve, not those of the flow."""
    project = chain_project(scratch, "gwt", "calls")
    model, flow, _ = solved(project, Call.local(scratch))
    options = TRANSPORTS[name].Options(porosity=0.2)

    def follow(call):
        return solve(model, name, options, call, upstream=(flow,))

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
    extra = "spinup = { max_cycles = 2, tol_head = 0.5, tol_stage = 0.5 }\n"
    result = spinup(chain_project(scratch, "gwt", "spin", extra=extra), Call.local(scratch))
    assert len(result.cycles) == 2  # max_cycles reached, each cycle a run of its own
    for cycle in result.cycles:
        assert cycle.run.status == "completed"
        data = cycle.run.dataset()
        assert "head" in data
        assert "concentration_no3" not in data  # no transport ran in a cycle
