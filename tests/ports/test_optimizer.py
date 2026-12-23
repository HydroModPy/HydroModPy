"""Port of the search methods: every row of METHODS finds the bottom of a small bowl."""

from __future__ import annotations

import logging
import os
import signal
from importlib import metadata
from pathlib import Path

import numpy as np
import pytest
from pydantic import BaseModel, ValidationError

from hydromodpy import registry
from hydromodpy.calibration import METHODS, Parameter, Score, search
from hydromodpy.calibration.method import Method
from hydromodpy.calibration.methods import method_named
from hydromodpy.errors import CalibrationError
from hydromodpy.options import description_of

NAMES = sorted(METHODS)
TRUE_K, TRUE_SY = 3e-5, 0.12
BUDGET = {"grid": 81, "da_mh_gp": 60, "gp_mapping": 25}
OPTIONS = {"da_mh_gp": {"n_init": 12, "chain_length": 200}}
BAD_OPTIONS = {
    "bisection": {"tolerance": -1.0},
    "cma_es": {"sigma0": -1.0},
    "da_mh_gp": {"chain_length": 0},
    "gp_mapping": {"n_init": 0},
    "grid": {"points": 1},
    "lhs": {"spread": "bogus"},
    "lhs_zoom": {"levels": [3]},
    "optuna": {"sampler": "bogus"},
    "scipy_de": {"popsize": 0},
    "scipy_nelder_mead": {"tolerance": -1.0},
}


def _process_state() -> dict[str, object]:
    """What rule 15 forbids an optimizer search to alter in its process."""
    return {
        "cwd": str(Path.cwd()),
        "environ": dict(os.environ),
        "signals": {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)},
        "root_handlers": list(logging.root.handlers),
    }


def bowl(values: dict[str, float]) -> Score:
    """The distance to the truth, in decades of K and in tenths of Sy, with its likelihood."""
    decades = np.log10(values["K"] / TRUE_K)
    tenths = (values.get("Sy", TRUE_SY) - TRUE_SY) / 0.1
    cost = float(np.hypot(decades, tenths))
    signed = float(-decades) if "Sy" not in values else None
    return Score(cost, signed, log_likelihood=-0.5 * (cost / 0.05) ** 2)


def space_of(name: str) -> dict[str, Parameter]:
    """One unknown for a method that takes only one, two for the others."""
    k = {"K": Parameter(1e-6, 1e-3, scale="log")}
    return k if METHODS[name].one_parameter else k | {"Sy": Parameter(0.01, 0.3)}


@pytest.mark.parametrize("name", NAMES)
def test_a_method_declares_its_contract_and_options(name):
    method = METHODS[name]
    assert isinstance(method, Method)
    assert callable(method.propose)
    assert issubclass(method.Options, BaseModel)
    assert method.Options.model_config.get("extra") == "forbid"
    for name, field in method.Options.model_fields.items():
        assert description_of(field), f"{name} says nothing of itself"
    assert isinstance(method.one_parameter, bool)
    assert isinstance(method.streams, bool)
    assert isinstance(method.signed, bool)
    with pytest.raises(ValidationError):
        method.Options.model_validate({"no_such_option_xyz": 1})


@pytest.mark.parametrize("name", NAMES)
def test_a_method_gets_near_the_bottom_and_repeats_itself(name):
    import optuna  # noqa: F401
    import sklearn.gaussian_process  # noqa: F401

    before = _process_state()
    budget = BUDGET.get(name, 60)
    first, again = (
        search(
            bowl, space_of(name), method=name, max_trials=budget, seed=3, **OPTIONS.get(name, {})
        )
        for _ in range(2)
    )
    assert _process_state() == before
    assert first.best.cost < 0.35, f"{name} ended {first.best.values}"
    assert len(first.trials) <= budget
    assert [t.values for t in first.trials] == [t.values for t in again.trials]


@pytest.mark.parametrize("name", NAMES)
def test_a_method_refuses_a_key_it_does_not_have(name):
    with pytest.raises(CalibrationError, match="E602"):
        search(bowl, space_of(name), method=name, no_such_option=1)


@pytest.mark.parametrize("name", sorted(BAD_OPTIONS))
def test_a_method_refuses_an_option_out_of_bounds(name):
    with pytest.raises(CalibrationError, match="E602"):
        search(bowl, space_of(name), method=name, max_trials=12, **BAD_OPTIONS[name])


@pytest.mark.parametrize("name", NAMES)
def test_a_method_refuses_an_unsupported_space_or_score(name):
    method = METHODS[name]
    if method.one_parameter:
        two = {"K": Parameter(1e-6, 1e-3, scale="log"), "Sy": Parameter(0.01, 0.3)}
        with pytest.raises(CalibrationError, match="E602"):
            search(bowl, two, method=name, max_trials=12)
    if method.signed:
        with pytest.raises(CalibrationError, match="E602"):
            search(lambda v: Score(1.0, None), space_of(name), method=name, max_trials=12)
    with pytest.raises(CalibrationError, match="E602"):
        search(bowl, space_of(name), method=name, max_trials=0)


def test_an_external_method_is_served(monkeypatch):
    place = "tests.ports.outside_calibration:MIDDLE"
    ep = metadata.EntryPoint("middle", place, "hydromodpy.calibration.optimizer")
    monkeypatch.setattr(registry, "entry_points", lambda group: [ep])
    name, method = method_named("middle")
    assert name == "middle"
    found = search(bowl, space_of("grid"), method=method)
    assert found.best.values["K"] == pytest.approx(10**-4.5)
