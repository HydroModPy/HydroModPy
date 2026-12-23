"""Port of the transports: every module of TRANSPORTS meets the contract and runs on a solved flow.

Each transport is solved on one small Model behind the flow its `REQUIRES` names, then read
into a `MemoryStore` beside the flow. The store must hold exactly the fields and tables of
its `WRITES`, with the axes and the units of `FIELDS`, and the folder of the flow must be
bit for bit the same after the transport ran in its own folder. A solute transport built with
a label stores its concentration under that label.
"""

from __future__ import annotations

import dataclasses
import hashlib
import logging
import os
import signal
import types
from pathlib import Path

import numpy as np
import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.fields import DIMENSIONS, FIELDS, solute_slug
from hydromodpy.model import Model
from hydromodpy.pipeline.run import run
from hydromodpy.solvers import TRANSPORTS, check, read, solve
from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.solvers.modflow_nwt import flow as nwt
from hydromodpy.solvers.modflow_nwt import solute as mt3dms
from hydromodpy.store import MemoryStore
from tests.refusals.test_transports import small_model
from tests.small_project import small

NAMES = sorted(TRANSPORTS)


def _process_state() -> dict[str, object]:
    """What rule 15 forbids a transport solve to alter in its process."""
    return {
        "cwd": str(Path.cwd()),
        "environ": dict(os.environ),
        "signals": {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)},
        "root_handlers": list(logging.root.handlers),
    }


SOLUTE_UNIT = "kg s-1"
"""The unit of the solute rows of the mass_balance table, kg/s."""

EXPECTED_UNITS = {
    "concentration": "kg m-3",
}
"""The units FIELDS declares for the fields a transport writes."""

LABEL = "NO3"
"""The label the tests give the solute, the one of its [transport.<label>] table."""


def transport_options(name: str) -> BaseModel:
    """The options of one transport, small enough for a one-day run on five cells."""
    given = {
        "modflow6_gwt": {"recharge_concentration": 0.05, "porosity": 0.2},
        "modflow6_prt": {"porosity": 0.2, "max_particles": 3},
        "modpath": {"porosity": 0.2, "draw": 3},
        "mt3dms": {"recharge_concentration": 0.05, "porosity": 0.2},
    }
    return TRANSPORTS[name].Options.model_validate(given[name])


def flow_name_of(name: str) -> str:
    """The flow solver a transport follows, the ("flow", solver) pair of its REQUIRES."""
    return next(solver for need, solver in TRANSPORTS[name].REQUIRES if need == "flow")


def flow_options(flow: str, transport: str) -> BaseModel:
    """The options of the flow a transport follows; MT3DMS also asks for its link file."""
    if flow == "modflow6":
        return mf6.Options(outer_dvclose=1e-9, inner_dvclose=1e-10)
    options = nwt.Options()
    if transport == "mt3dms":
        options = mt3dms.flow_options(options)
    return options


def small_strip() -> Model:
    """A flat five-cell strip held at 9 m on its west cell, so the water moves east."""
    return small_model()


def solved_flow(model, name: str, scratch: Path):
    """Solve the flow a transport follows, in its own folder under `scratch`."""
    flow = flow_name_of(name)
    call = Call.local(scratch / f"flow_{flow}")
    return solve(model, flow, flow_options(flow, name), call)


def folder_digest(folder: Path) -> dict[str, tuple[int, str]]:
    """The name, size and SHA-256 of every file of a folder, keyed by relative path."""
    out = {}
    for file in sorted(p for p in folder.rglob("*") if p.is_file()):
        out[str(file.relative_to(folder))] = (
            file.stat().st_size,
            hashlib.sha256(file.read_bytes()).hexdigest(),
        )
    return out


def expected_field_keys(name: str, label: str = LABEL) -> set[str]:
    """The store keys a transport adds: concentration_<slug> or particle_tracks."""
    if "concentration" in TRANSPORTS[name].WRITES:
        return {f"concentration_{solute_slug(label)}"}
    return set(TRANSPORTS[name].WRITES)


def stored_new_keys(store: MemoryStore, before: set[str]) -> set[str]:
    return (set(store.fields) | set(store.tables)) - before


@pytest.mark.parametrize("name", NAMES)
def test_the_contract_holds(name):
    assert check(TRANSPORTS[name]) == []


@pytest.mark.parametrize("name", NAMES)
def test_options_forbids_extra_keys_describes_fields_and_refuses_bad_porosity(name):
    options = TRANSPORTS[name].Options
    assert issubclass(options, BaseModel)
    assert options.model_config.get("extra") == "forbid"
    with pytest.raises(ValidationError):
        options.model_validate({"no_such_key_xyz": 1})
    for field_name, info in options.model_fields.items():
        if field_name != "solver":
            assert info.description and info.description.strip(), f"{name}.{field_name}"
    with pytest.raises(ValidationError):
        options.model_validate({"porosity": 0.0})


@pytest.mark.parametrize("name", NAMES)
def test_a_transport_refuses_to_run_without_an_upstream_flow(name, scratch):
    with pytest.raises(SolverError) as caught:
        solve(small_strip(), name, transport_options(name), Call.local(scratch / "tr"))
    assert caught.value.code == "E407"


@pytest.mark.parametrize("name", NAMES)
def test_solve_then_read_writes_exactly_the_declared_results(name, scratch):
    import flopy  # noqa: F401

    model = small_strip()
    flow = solved_flow(model, name, scratch)
    before_flow = folder_digest(flow.folder)
    before_state = _process_state()
    sim = solve(
        model,
        name,
        transport_options(name),
        Call.local(scratch / "tr"),
        upstream=(flow,),
        label=LABEL,
    )
    # the transport works in its own folder: the files of the flow are the same ones
    assert folder_digest(flow.folder) == before_flow

    store = MemoryStore(precision="exact")
    read(flow, store)
    before = set(store.fields) | set(store.tables)
    read(sim, store)
    assert _process_state() == before_state

    added = stored_new_keys(store, before)
    # the flow wrote the water rows of mass_balance already, so only the fields are new
    assert added == expected_field_keys(name)

    nlay, n = model.column.botm.shape
    active = np.asarray(model.column.idomain) > 0
    for key in added & set(store.fields):
        field = "concentration" if key.startswith("concentration_") else key
        values = store.fields[key]
        assert values.ndim == len(DIMENSIONS[FIELDS[field].shape]), key
        assert FIELDS[field].units == EXPECTED_UNITS[field], key
        if field == "concentration":
            assert values.shape == (store.time.size, nlay, n)
            assert np.isfinite(values[:, active]).all()  # a wet active cell holds a solute
            assert (values[:, active] >= 0.0).all()
    if "particle_tracks" in TRANSPORTS[name].WRITES:
        tracks = store.tables["particle_tracks"]
        assert len(tracks) > 0
        assert (tracks["transport"] == LABEL).all()
        assert np.isfinite(tracks["time"].to_numpy()).all()
    if "mass_balance" in TRANSPORTS[name].WRITES:
        solute = store.tables["mass_balance"]
        solute = solute[solute["quantity"] == LABEL].reset_index(drop=True)
        assert len(solute) == store.time.size
        assert (solute["unit"] == SOLUTE_UNIT).all()
        assert (solute["total_in"].to_numpy() > 0.0).all()  # the recharge brings the solute


def test_a_label_reaches_the_store_of_a_solute_transport(scratch):
    """solve(..., label="NO3") names the solute: concentration_no3 and the NO3 budget rows."""
    model = small_strip()
    flow = solved_flow(model, "modflow6_gwt", scratch)
    sim = solve(
        model,
        "modflow6_gwt",
        transport_options("modflow6_gwt"),
        Call.local(scratch / "tr"),
        upstream=(flow,),
        label=LABEL,
    )
    store = MemoryStore(precision="exact")
    read(flow, store)
    read(sim, store)
    key = f"concentration_{solute_slug(LABEL)}"
    assert key in store.fields
    solute = store.tables["mass_balance"]
    assert (solute["quantity"] == LABEL).any()
    assert not (solute["quantity"] == "solute").any()


@pytest.mark.parametrize("name", NAMES)
def test_a_transport_reads_the_same_flow_twice_with_the_same_result(name, scratch):
    model = small_strip()
    flow = solved_flow(model, name, scratch)
    stores = []
    for turn in range(2):
        sim = solve(
            model,
            name,
            transport_options(name),
            Call.local(scratch / f"tr{turn}"),
            upstream=(flow,),
        )
        store = MemoryStore(precision="exact")
        read(flow, store)
        read(sim, store)
        stores.append(store)
    for key in expected_field_keys(name, label="solute"):
        if key in stores[0].fields:
            np.testing.assert_array_equal(stores[0].fields[key], stores[1].fields[key])
        else:
            np.testing.assert_array_equal(
                stores[0].tables[key]["time"].to_numpy(),
                stores[1].tables[key]["time"].to_numpy(),
            )
    if "mass_balance" in TRANSPORTS[name].WRITES:
        solute_name = "solute"
        columns = ("total_in", "total_out", "storage_in", "storage_out", "percent_error")
        a = stores[0].tables["mass_balance"]
        b = stores[1].tables["mass_balance"]
        a = a[a["quantity"] == solute_name][list(columns)].reset_index(drop=True)
        b = b[b["quantity"] == solute_name][list(columns)].reset_index(drop=True)
        np.testing.assert_array_equal(a.to_numpy(dtype=float), b.to_numpy(dtype=float))


def test_two_transports_on_one_flow_do_not_disturb_each_other(scratch):
    """GWT and PRT share one solved flow; each reads it again and gets its own result."""
    model = small_strip()
    flow = solved_flow(model, "modflow6_gwt", scratch)
    before = folder_digest(flow.folder)

    def gwt_store(tag: str) -> MemoryStore:
        sim = solve(
            model,
            "modflow6_gwt",
            transport_options("modflow6_gwt"),
            Call.local(scratch / tag),
            upstream=(flow,),
        )
        store = MemoryStore(precision="exact")
        read(flow, store)
        read(sim, store)
        return store

    first = gwt_store("gwt_a")
    prt = solve(
        model,
        "modflow6_prt",
        transport_options("modflow6_prt"),
        Call.local(scratch / "prt"),
        upstream=(flow,),
    )
    prt_store = MemoryStore(precision="exact")
    read(flow, prt_store)
    read(prt, prt_store)
    second = gwt_store("gwt_b")

    np.testing.assert_array_equal(
        first.fields["concentration_solute"], second.fields["concentration_solute"]
    )
    assert "particle_tracks" in prt_store.tables  # the PRT tracks are beside the flow results
    assert folder_digest(flow.folder) == before


@pytest.mark.parametrize("name", ("modflow6_gwt", "mt3dms"))
def test_keep_limits_what_is_stored(name, scratch):
    """`keep` holds the names stored: the solute table alone, or the concentration alone."""
    model = small_strip()
    flow = solved_flow(model, name, scratch)
    sim = solve(model, name, transport_options(name), Call.local(scratch / "tr"), upstream=(flow,))
    store = MemoryStore(precision="exact")
    read(flow, store)
    before = set(store.fields) | set(store.tables)
    read(sim, store, keep=frozenset({"mass_balance"}))
    # the flow wrote the water rows of the table already, so no key is new: only the
    # solute rows are added, and `keep` held the concentration back
    assert stored_new_keys(store, before) == set()
    solute = store.tables["mass_balance"]
    assert (solute["quantity"] == "solute").any()
    assert "concentration_solute" not in store.fields

    store = MemoryStore(precision="exact")
    read(flow, store)
    before = set(store.fields) | set(store.tables)
    read(sim, store, keep=frozenset({"concentration"}))
    assert stored_new_keys(store, before) == {"concentration_solute"}
    solute = store.tables["mass_balance"]
    assert not (solute["quantity"] == "solute").any()


def test_a_plugin_transport_runs_through_solve_without_being_registered(scratch):
    """A module object written next to the test plays a transport like a registered one."""
    from hydromodpy.solvers import Sim

    model = small_strip()
    flow = solved_flow(model, "modflow6_gwt", scratch)

    plugin = types.ModuleType("notebook_transport")

    class Options(BaseModel):
        model_config = ConfigDict(extra="forbid")

    plugin.KIND = "transport"
    plugin.REQUIRES = (("flow", "modflow6"), ("field", "connection_flow"))
    plugin.SUPPORTS = frozenset()
    plugin.MESHES = frozenset({"regular"})
    plugin.COLUMN = None
    plugin.MUTABLE = frozenset()
    plugin.WRITES = ("cell_activity",)
    plugin.Options = Options

    def build(model, options, call, upstream=(), label=None):
        return Sim(model, options, call, solver=plugin, native={}, folder=None)

    def run(sim, on_step=None):
        return sim

    def read_plugin(sim, store, keep=None):
        if keep is None or "cell_activity" in keep:
            store.write_field("cell_activity", np.asarray(sim.model.column.idomain))

    plugin.build, plugin.run, plugin.read = build, run, read_plugin
    assert check(plugin) == []

    sim = solve(model, plugin, Options(), Call.local(scratch / "plugin"), upstream=(flow,))
    assert sim.solver is plugin  # solve set the module itself on the Sim
    store = MemoryStore(precision="exact")
    read(sim, store)
    np.testing.assert_array_equal(store.fields["cell_activity"], np.asarray(model.column.idomain))


@pytest.mark.parametrize("name", NAMES)
def test_a_transport_stops_at_the_time_limit_of_its_flow(name, scratch):
    """[solver] time_limit bounds the transports too."""
    model = small_strip()
    flow = solved_flow(model, name, scratch)
    hurried = dataclasses.replace(
        flow, options=flow.options.model_copy(update={"time_limit": 1e-9})
    )
    with pytest.raises(SolverError, match="E402"):
        solve(model, name, transport_options(name), Call.local(scratch / "tr"), upstream=(hurried,))


def test_three_solutes_keep_their_solver_files_apart(scratch):
    sets = [
        f'transport.{label}={{solver="modflow6_gwt", porosity=0.1}}' for label in ("a", "b", "c")
    ]
    done = run(small(scratch, "run.keep_solver_files=true", *sets))
    kept = sorted(p.name for p in (done.path / "solver").iterdir())
    assert len(kept) == 4, kept
    assert [name.rpartition("_")[2] for name in kept[1:]] == ["a", "b", "c"]
