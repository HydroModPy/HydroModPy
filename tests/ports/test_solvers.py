"""Port of the solvers: every module of SOLVERS meets the contract, by name."""

from __future__ import annotations

import ast
import dataclasses
import inspect
import logging
import os
import signal
import time
from pathlib import Path

import pytest
from pydantic import BaseModel, ValidationError

from hydromodpy.call import Call
from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.fields import FIELDS, SERIES
from hydromodpy.pipeline.run import binaries_of, run
from hydromodpy.platform import bin_dir, binary_version
from hydromodpy.solvers import SOLVERS, TRANSPORTS, check, options_class, time_limit
from hydromodpy.store import TABLES
from tests.small_project import TEXT, small, small_file

NAMES = sorted(SOLVERS)


def _process_state() -> dict[str, object]:
    """What rule 15 forbids a solver run to alter in its process."""
    return {
        "cwd": str(Path.cwd()),
        "environ": dict(os.environ),
        "signals": {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)},
        "root_handlers": list(logging.root.handlers),
    }


def test_the_solvers_are_known():
    assert {"modflow6", "linear_reservoir"} <= set(NAMES)


@pytest.mark.parametrize("name", NAMES)
def test_the_contract_holds(name):
    assert check(SOLVERS[name]) == []


@pytest.mark.parametrize("name", NAMES)
def test_options_is_a_pydantic_class_that_forbids_extra_keys(name):
    options = SOLVERS[name].Options
    assert issubclass(options, BaseModel)
    assert options.model_config.get("extra") == "forbid"
    with pytest.raises(ValidationError):
        options.model_validate({"no_such_key_xyz": 1})
    # Every non-discriminator field describes itself (the tag field `name` lacks one in v2).
    for field_name, info in options.model_fields.items():
        if field_name != "name":
            assert info.description and info.description.strip(), f"{name}.{field_name}"


@pytest.mark.parametrize("name", [*NAMES, *TRANSPORTS])
def test_options_come_before_the_first_function(name):
    """A reader finds the options at the same place in every file, just after the constants."""
    options = {**SOLVERS, **TRANSPORTS}[name].Options
    tree = ast.parse(Path(inspect.getfile(options)).read_text(encoding="utf-8"))
    blocks = [node for node in tree.body if isinstance(node, ast.FunctionDef | ast.ClassDef)]
    at = next(i for i, node in enumerate(blocks) if node.name == "Options")
    # only the tables of numbers the options hold may stand above them
    assert all([base.id for base in node.bases] == ["Numbers"] for node in blocks[:at])


@pytest.mark.parametrize("name", NAMES)
def test_options_refuses_an_out_of_bounds_time_limit(name):
    extra = {"time_constant": "30 days"} if name == "linear_reservoir" else {}
    with pytest.raises(ValidationError):
        SOLVERS[name].Options.model_validate({"time_limit": -1.0} | extra)


@pytest.mark.parametrize("name", NAMES)
def test_a_solver_refuses_a_mesh_it_does_not_support(name, scratch):
    unsupported = next(
        m for m in ("catchment", "regular", "triangle") if m not in SOLVERS[name].MESHES
    )
    if name == "linear_reservoir":
        small_file(scratch, TEXT.partition("[model]")[0] + '[model]\nrecharge = "1 mm/day"\n')
    sets = [f'solver.name="{name}"', f'mesh.engine="{unsupported}"']
    if name == "linear_reservoir":
        sets.append('solver.time_constant="30 days"')
    with pytest.raises(ConfigError) as caught:
        run(small(scratch, *sets))
    assert caught.value.code == "E101"


@pytest.mark.parametrize("name", NAMES)
def test_a_solver_completes_one_small_run_and_leaves_process_state_alone(name, scratch):
    import flopy  # noqa: F401
    import geopandas  # noqa: F401
    import rasterio  # noqa: F401
    import xarray  # noqa: F401
    import zarr  # noqa: F401

    if name == "linear_reservoir":
        small_file(scratch, TEXT.partition("[model]")[0] + '[model]\nrecharge = "1 mm/day"\n')
    sets = [f'solver.name="{name}"']
    if name == "linear_reservoir":
        sets += ['solver.time_constant="30 days"', 'mesh.engine="catchment"']
    if name == "boussinesq":
        sets += ['mesh.engine="triangle"', 'mesh.cell_size="250 m"']
    project = small(scratch, *sets)
    before = _process_state()
    done = run(project)
    assert _process_state() == before
    assert done.status == "completed"
    assert done.problems() == []


@pytest.mark.parametrize("name", NAMES)
def test_writes_names_exist(name):
    known = set(FIELDS) | set(SERIES) | set(TABLES)
    assert set(SOLVERS[name].WRITES) <= known


@pytest.mark.parametrize("name", NAMES)
def test_kind_and_sets(name):
    module = SOLVERS[name]
    assert module.KIND in ("flow", "transport")
    assert isinstance(module.SUPPORTS, frozenset)
    assert isinstance(module.MESHES, frozenset) and module.MESHES
    assert isinstance(module.MUTABLE, frozenset)
    assert not module.MUTABLE or callable(module.rerun)


@pytest.mark.parametrize("name", NAMES)
def test_every_solver_is_a_tag_of_the_flat_solver_options(name):
    """[solver] name = "<name>" validates: one discriminated union, one flat class per name."""
    from pydantic import TypeAdapter

    options = TypeAdapter(options_class("flow")).validate_python(
        {"name": name} | ({"time_constant": "30 days"} if name == "linear_reservoir" else {})
    )
    assert options.name == name


def test_check_names_the_gaps_of_a_toy_module():
    import types

    toy = types.ModuleType("toy")
    gaps = check(toy)
    assert gaps and all(g.startswith("no ") for g in gaps)


def test_check_accepts_a_toy_module_that_holds_the_contract():
    import types

    from pydantic import BaseModel, ConfigDict

    from hydromodpy.solvers import FUNCTIONS, NAMES

    class Options(BaseModel):
        model_config = ConfigDict(extra="forbid")

    toy = types.ModuleType("toy")
    for n in NAMES:
        setattr(toy, n, ())
    for f in FUNCTIONS:
        setattr(toy, f, lambda *a, **k: None)
    toy.KIND, toy.Options, toy.WRITES, toy.MUTABLE = "flow", Options, ("head",), ()
    assert check(toy) == ["no BOUNDARY_TYPES"]
    toy.BOUNDARY_TYPES = ()
    assert check(toy) == []
    toy.WRITES = ("not_a_field",)
    assert check(toy) == [
        "WRITES names fields, series or tables that do not exist: ['not_a_field']"
    ]


def test_a_solver_entry_point_is_served_by_name(monkeypatch):
    """A module of the hydromodpy.solver group is served like a built-in solver (S05)."""
    from importlib import metadata

    from hydromodpy import registry
    from hydromodpy.solvers import known_solvers, module_of, reservoir

    point = metadata.EntryPoint(
        name="toy_reservoir", value="hydromodpy.solvers.reservoir", group="hydromodpy.solver"
    )
    shadow = metadata.EntryPoint(
        name="modflow6", value="hydromodpy.solvers.reservoir", group="hydromodpy.solver"
    )
    monkeypatch.setattr(
        registry,
        "entry_points",
        lambda group: [p for p in (point, shadow) if p.group == registry.PREFIX + group],
    )
    with pytest.warns(UserWarning, match="plugin 'modflow6'"):
        known = known_solvers()
    assert known["toy_reservoir"] is reservoir
    assert known["modflow6"] is SOLVERS["modflow6"]
    with pytest.warns(UserWarning):
        assert module_of("toy_reservoir") is reservoir


@pytest.mark.parametrize("name", sorted({**SOLVERS, **TRANSPORTS}))
def test_every_solver_declares_the_binaries_it_runs(name):
    """A shipped module says what it runs, so the solution key holds its digest."""
    module = {**SOLVERS, **TRANSPORTS}[name]
    assert isinstance(module.BINARIES, tuple)
    for file in binaries_of(module):
        assert (bin_dir() / file).is_file(), file


@pytest.mark.parametrize("name", NAMES)
def test_a_solver_stops_at_its_time_limit(name, scratch):
    if name == "linear_reservoir":
        aquifer = '[model]\nrecharge = "1 mm/day"\n'
        small_file(scratch, TEXT.partition("[model]")[0] + aquifer)
    sets = [f'solver.name="{name}"', 'solver.time_limit="1e-9 s"']
    if name == "linear_reservoir":
        sets += ['solver.time_constant="30 days"', 'mesh.engine="catchment"']
    if name == "boussinesq":
        sets += ['mesh.engine="triangle"', 'mesh.cell_size="200 m"']
    with pytest.raises(SolverError, match="E402"):
        run(small(scratch, *sets))


def test_a_time_limit_is_never_above_what_the_call_allows(scratch):
    options = SOLVERS["modflow6"].Options(time_limit="2 h")
    call = Call.local(scratch)
    bounded = dataclasses.replace(call, bounds=dataclasses.replace(call.bounds, seconds=60.0))
    assert time_limit(options, call) == 7200.0
    assert time_limit(options, bounded) == 60.0
    assert time_limit(options, dataclasses.replace(call, deadline=time.monotonic() - 1.0)) == 0.0


def test_a_version_probe_writes_nothing_in_the_current_folder(tmp_path, monkeypatch):
    """MODPATH writes a log where it starts, so the probe has a folder of its own."""
    monkeypatch.chdir(tmp_path)
    for stem in ("mp6", "mp7"):
        binary_version(bin_dir() / stem)
    assert not list(tmp_path.iterdir())
