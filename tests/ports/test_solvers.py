"""Port of the solvers: every module of SOLVERS meets the contract, by name."""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from hydromodpy.fields import FIELDS, SERIES
from hydromodpy.solvers import SOLVERS, check, name_of, solver_section
from hydromodpy.store import TABLES

NAMES = sorted(SOLVERS)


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
    with pytest.raises(ValueError):
        options.model_validate({"no_such_key_xyz": 1})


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
def test_the_name_of_a_module_is_its_key(name):
    assert name_of(SOLVERS[name]) == name


@pytest.mark.parametrize("name", NAMES)
def test_the_solver_section_has_one_key_per_solver(name):
    assert name in solver_section().model_fields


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
        registry.metadata,
        "entry_points",
        lambda *, group: [p for p in (point, shadow) if p.group == group],
    )
    with pytest.warns(UserWarning, match="plugin 'modflow6'"):
        known = known_solvers()
    assert known["toy_reservoir"] is reservoir
    assert known["modflow6"] is SOLVERS["modflow6"]
    with pytest.warns(UserWarning):
        assert module_of("toy_reservoir") is reservoir
    with pytest.warns(UserWarning):
        assert "toy_reservoir" in solver_section().model_fields
