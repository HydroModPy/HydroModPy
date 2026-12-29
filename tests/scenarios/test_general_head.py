"""A head written with a conductance runs as an exchange, from the project to the budget."""

from __future__ import annotations

import numpy as np
import pytest

import hydromodpy as hmp
from hydromodpy.errors import SolverError
from hydromodpy.model.boundaries import GeneralHead
from hydromodpy.model.initial import steady_forcing

LEVELS = [23.0, 25.0, 17.0]  # m, over then under the water table


def project(folder, solver="modflow6", **run):
    return hmp.config.from_dict(
        {
            "run": {
                "name": "far",
                "start": "2001-01-01",
                "end": "2001-03-31",
                "step": "1 month",
                **run,
            },
            "solver": {"name": solver},
            "site": {"crs": "EPSG:2154", "synthetic": {"size": [1000, 1000], "cells": [10, 10]}},
            "model": {
                "thickness": "30 m",
                "K": "1e-4 m/s",
                "Sy": 0.05,
                "recharge": "0.8 mm/day",
                "boundaries": {
                    "west": {"values": LEVELS, "unit": "m", "conductance": "1e-4 m2/s"},
                    "east": {"value": "22 m"},
                },
            },
        },
        folder,
    )


def test_the_exchange_follows_its_law_and_closes_the_budget(scratch):
    asked = project(scratch, first_period="transient")
    model = hmp.prepare(asked).model
    far = next(b for b in model.boundaries if isinstance(b, GeneralHead))
    start = next(b for b in steady_forcing(model).boundaries if isinstance(b, GeneralHead))
    np.testing.assert_allclose(start.head, np.average(LEVELS, weights=[31, 28, 31]))

    run = hmp.run(asked)
    head = run.field("head").values[:, far.layers, far.cells]
    law = (far.conductance * (far.head - head)).sum(axis=1)
    budget = run.table("budgets")
    budget = budget[(budget["term"] == "budget_general_head") & (budget["zone_id"] == "domain")]
    np.testing.assert_allclose(budget["flux_in"] - budget["flux_out"], law, rtol=1e-3)
    assert law[1] > 0.0 > law[2]
    assert abs(run.table("mass_balance")["percent_error"]).max() < 0.1


def test_a_run_cut_in_windows_gives_the_heads_of_the_run_in_one_piece(scratch):
    whole = hmp.run(project(scratch)).field("head").values
    windows = hmp.run(project(scratch, name="cut", chunk="1 month")).chain()
    assert len(windows) == 3
    cut = np.concatenate([one.field("head").values for one in windows])
    np.testing.assert_allclose(cut, whole, atol=1e-3)


def test_another_solver_refuses_it_when_the_project_is_read(scratch):
    with pytest.raises(SolverError, match=r"does not read \[model.boundaries\] \(general_head\)"):
        project(scratch, solver="modflow_nwt")
