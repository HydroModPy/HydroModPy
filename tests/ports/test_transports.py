"""Port of the transports: every module of TRANSPORTS meets the contract and runs on a solved flow.

Each transport is solved on one small Model behind the flow its `REQUIRES` names, then read
into a `MemoryStore` beside the flow. The store must hold exactly the fields and tables of
its `WRITES`, with the axes and the units of `FIELDS`, and the folder of the flow must be
bit for bit the same after the transport ran in its own folder.
"""

from __future__ import annotations

import hashlib
import types
from pathlib import Path

import numpy as np
import pytest
from pydantic import BaseModel, ConfigDict

from hydromodpy.call import Call
from hydromodpy.fields import DIMENSIONS, FIELDS
from hydromodpy.solvers import TRANSPORTS, check, mf6, mt3dms, nwt, read, solve
from hydromodpy.store import MemoryStore
from tests.unit.test_mf6_build import fixed_head, small_model

NAMES = sorted(TRANSPORTS)

SOLUTE_UNIT = "kg s-1"
"""The unit of the solute rows of the mass_balance table, kg/s."""

EXPECTED_UNITS = {
    "concentration": "kg m-3",
    "particle_x": "m",
    "particle_y": "m",
    "particle_z": "m",
    "particle_time": "d",
    "particle_status": "1",
    "particle_reason": "1",
    "particle_endpoint_x": "m",
    "particle_endpoint_y": "m",
    "particle_endpoint_z": "m",
    "particle_endpoint_time": "d",
}
"""The units FIELDS declares for the fields a transport writes."""


def transport_options(name: str) -> BaseModel:
    """The options of one transport, small enough for a one-day run on five cells."""
    given = {
        "modflow6": {"spc_name": "NO3", "sconc_input": 0.05, "porosity": 0.2},
        "modflow6_prt": {"porosity": 0.2, "max_particles": 3},
        "modpath": {"porosity": 0.2, "sel_random": 3},
        "mt3dms": {"spc_name": "NO3", "sconc_input": 0.05, "porosity": 0.2},
    }
    return TRANSPORTS[name].Options.model_validate(given[name])


def flow_name_of(name: str) -> str:
    """The flow solver a transport follows, the ("flow", solver) pair of its REQUIRES."""
    return next(solver for need, solver in TRANSPORTS[name].REQUIRES if need == "flow")


def flow_options(flow: str, transport: str) -> BaseModel:
    """The options of the flow a transport follows; MT3DMS also asks for its link file."""
    if flow == "modflow6":
        return mf6.Options(
            name="m", runtime={"mf6_outer_dvclose": 1e-9, "mf6_inner_dvclose": 1e-10}
        )
    options = nwt.Options(name="f")
    if transport == "mt3dms":
        options = mt3dms.flow_options(options)
    return options


def small_strip() -> object:
    """A flat five-cell strip held at 9 m on its west cell, so the water moves east."""
    return small_model(nrow=1, ncol=5, boundaries=(fixed_head([0], 9.0),))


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


def expected_field_keys(name: str) -> set[str]:
    """The store keys a transport adds: the concentration under its species, the rest as named."""
    if "concentration" in TRANSPORTS[name].WRITES:
        species = transport_options(name).spc_name
        return {f"concentration/{species}"}
    return set(TRANSPORTS[name].WRITES)


def stored_new_keys(store: MemoryStore, before: set[str]) -> set[str]:
    return (set(store.fields) | set(store.tables)) - before


@pytest.mark.parametrize("name", NAMES)
def test_the_contract_holds(name):
    assert check(TRANSPORTS[name]) == []


@pytest.mark.parametrize("name", NAMES)
def test_solve_then_read_writes_exactly_the_declared_results(name, scratch):
    model = small_strip()
    flow = solved_flow(model, name, scratch)
    before_flow = folder_digest(flow.folder)
    sim = solve(model, name, transport_options(name), Call.local(scratch / "tr"), upstream=(flow,))
    # the transport works in its own folder: the files of the flow are the same ones
    assert folder_digest(flow.folder) == before_flow

    store = MemoryStore(precision="exact")
    read(flow, store)
    before = set(store.fields) | set(store.tables)
    read(sim, store)

    added = stored_new_keys(store, before)
    # the flow wrote the water rows of mass_balance already, so only the fields are new
    assert added == expected_field_keys(name)

    nlay, n = model.column.botm.shape
    active = np.asarray(model.column.idomain) > 0
    for key in added & set(store.fields):
        field = key.split("/")[0]
        values = store.fields[key]
        assert values.ndim == len(DIMENSIONS[FIELDS[field].shape]), key
        assert FIELDS[field].units == EXPECTED_UNITS[field], key
        if field == "concentration":
            assert values.shape == (store.time.size, nlay, n)
            assert np.isfinite(values[:, active]).all()  # a wet active cell holds a solute
            assert (values[:, active] >= 0.0).all()
        else:  # a track field: the first record of each particle, or its endpoint, is finite
            if values.ndim == 2:
                assert np.isfinite(values[:, 0]).all(), key
            else:
                assert np.isfinite(values).all(), key
    if "mass_balance" in TRANSPORTS[name].WRITES:
        solute = store.tables["mass_balance"]
        solute = solute[solute["quantity"] == "solute"].reset_index(drop=True)
        assert len(solute) == store.time.size
        assert (solute["unit"] == SOLUTE_UNIT).all()
        assert (solute["total_in"].to_numpy() > 0.0).all()  # the recharge brings the solute


@pytest.mark.parametrize("name", NAMES)
def test_a_transport_reads_the_same_flow_twice_with_the_same_result(name, scratch):
    model = small_strip()
    flow = solved_flow(model, name, scratch)
    stores = []
    for run in range(2):
        sim = solve(
            model, name, transport_options(name), Call.local(scratch / f"tr{run}"), upstream=(flow,)
        )
        store = MemoryStore(precision="exact")
        read(flow, store)
        read(sim, store)
        stores.append(store)
    for key in expected_field_keys(name):
        np.testing.assert_array_equal(stores[0].fields[key], stores[1].fields[key])
    if "mass_balance" in TRANSPORTS[name].WRITES:
        columns = ("total_in", "total_out", "storage_in", "storage_out", "percent_error")
        a = stores[0].tables["mass_balance"]
        b = stores[1].tables["mass_balance"]
        a = a[a["quantity"] == "solute"][list(columns)].reset_index(drop=True)
        b = b[b["quantity"] == "solute"][list(columns)].reset_index(drop=True)
        np.testing.assert_array_equal(a.to_numpy(dtype=float), b.to_numpy(dtype=float))


def test_two_transports_on_one_flow_do_not_disturb_each_other(scratch):
    """GWT and PRT share one solved flow; each reads it again and gets its own result."""
    model = small_strip()
    flow = solved_flow(model, "modflow6", scratch)
    before = folder_digest(flow.folder)

    def gwt_store(tag: str) -> MemoryStore:
        sim = solve(
            model,
            "modflow6",
            transport_options("modflow6"),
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
        first.fields["concentration/NO3"], second.fields["concentration/NO3"]
    )
    assert "particle_x" in prt_store.fields  # the PRT tracks are beside the flow results
    assert folder_digest(flow.folder) == before


@pytest.mark.parametrize("name", ("modflow6", "mt3dms"))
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
    assert "concentration/NO3" not in store.fields

    store = MemoryStore(precision="exact")
    read(flow, store)
    before = set(store.fields) | set(store.tables)
    read(sim, store, keep=frozenset({"concentration"}))
    assert stored_new_keys(store, before) == {"concentration/NO3"}
    solute = store.tables["mass_balance"]
    assert not (solute["quantity"] == "solute").any()


def test_a_plugin_transport_runs_through_solve_without_being_registered(scratch):
    """A module object written next to the test plays a transport like a registered one."""
    from hydromodpy.solvers import Sim

    model = small_strip()
    flow = solved_flow(model, "modflow6", scratch)

    plugin = types.ModuleType("notebook_transport")

    class Options(BaseModel):
        model_config = ConfigDict(extra="forbid")

    plugin.KIND = "transport"
    plugin.REQUIRES = (("flow", "modflow6"), ("field", "face_flow"))
    plugin.SUPPORTS = frozenset()
    plugin.MESHES = frozenset({"regular"})
    plugin.COLUMN = None
    plugin.MUTABLE = frozenset()
    plugin.WRITES = ("idomain",)
    plugin.Options = Options

    def build(model, options, call, upstream=()):
        return Sim(model, options, call, solver=plugin, native={}, folder=None)

    def run(sim, on_step=None):
        return sim

    def read_plugin(sim, store, keep=None):
        if keep is None or "idomain" in keep:
            store.write_field("idomain", np.asarray(sim.model.column.idomain))

    plugin.build, plugin.run, plugin.read = build, run, read_plugin
    assert check(plugin) == []

    sim = solve(model, plugin, Options(), Call.local(scratch / "plugin"), upstream=(flow,))
    assert sim.solver is plugin  # solve set the module itself on the Sim
    store = MemoryStore(precision="exact")
    read(sim, store)
    np.testing.assert_array_equal(store.fields["idomain"], np.asarray(model.column.idomain))
