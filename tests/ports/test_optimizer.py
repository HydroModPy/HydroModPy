"""Port of the search methods: every row of METHODS finds the bottom of a small bowl."""

from __future__ import annotations

from importlib import metadata

import numpy as np
import pytest

from hydromodpy import registry
from hydromodpy.calibration import METHODS, Parameter, Score, search
from hydromodpy.calibration.methods import method_named
from hydromodpy.errors import CalibrationError

NAMES = sorted(METHODS)
TRUE_K, TRUE_SY = 3e-5, 0.12
BUDGET = {"grid": 81, "da_mh_gp": 60}
OPTIONS = {"da_mh_gp": {"n_init": 12, "chain_length": 200}}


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
def test_a_method_gets_near_the_bottom_and_repeats_itself(name):
    budget = BUDGET.get(name, 60)
    first, again = (
        search(
            bowl, space_of(name), method=name, max_trials=budget, seed=3, **OPTIONS.get(name, {})
        )
        for _ in range(2)
    )
    assert first.best.cost < 0.35, f"{name} ended {first.best.values}"
    assert len(first.trials) <= budget
    assert [t.values for t in first.trials] == [t.values for t in again.trials]


@pytest.mark.parametrize("name", NAMES)
def test_a_method_refuses_a_key_it_does_not_have(name):
    with pytest.raises(CalibrationError, match="E602"):
        search(bowl, space_of(name), method=name, no_such_option=1)


def test_an_external_method_is_served(monkeypatch):
    place = "tests.ports.outside_calibration:MIDDLE"
    ep = metadata.EntryPoint("middle", place, "hydromodpy.calibration.optimizer")
    monkeypatch.setattr(registry, "entry_points", lambda group: [ep])
    name, method = method_named("middle")
    assert name == "middle"
    found = search(bowl, space_of("grid"), method=method)
    assert found.best.values["K"] == pytest.approx(10**-4.5)
