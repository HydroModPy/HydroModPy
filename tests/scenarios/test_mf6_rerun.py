"""`rerun` of MODFLOW 6 on a project: a new K or storage in a copy of the solved folder."""

from __future__ import annotations

import dataclasses
import hashlib
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.model.initial import SteadyStart
from hydromodpy.solvers import mf6, solve
from tests.scenarios.test_mf6_packages import built


@pytest.fixture
def base(scratch):
    """The demo project, solved once."""
    model, name, options, call = built(scratch, "demo_mf6.toml")
    return solve(model, name, options, call)


def inputs(folder: Path) -> dict[str, str]:
    """The hash of each input file, without the header line where flopy writes the date."""
    return {
        path.name: hashlib.sha256(path.read_bytes().partition(b"\n")[2]).hexdigest()
        for path in folder.iterdir()
        if path.suffix[1:] in {"disv", "ic", "npf", "sto", "drn", "rcha", "oc", "tdis", "ims"}
    }


def test_a_rerun_gives_the_inputs_and_the_heads_of_a_new_build(base):
    before, heads = inputs(base.folder), base.native["heads"].copy()
    for factor in (2.0, 3.0):  # two trials from one solved run
        model = dataclasses.replace(base.model, K=base.model.K * factor, Sy=base.model.Sy * 0.9)
        again = solve(model, "modflow6", base.options, base.call, previous=base)
        fresh = solve(model, "modflow6", base.options, base.call)
        assert again.folder not in (base.folder, fresh.folder)
        assert inputs(again.folder) == inputs(fresh.folder)
        np.testing.assert_array_equal(again.native["heads"], fresh.native["heads"])
    assert inputs(base.folder) == before
    np.testing.assert_array_equal(base.native["heads"], heads)


def test_a_change_the_copy_cannot_hold_needs_a_build(base):
    model = base.model
    tilted = {"angle1": np.full(np.shape(model.K), 10.0)}
    for changes in (
        {"recharge": model.recharge * 1.5},
        {"K22": model.K * 0.5},
        {"angles": tilted},
        {"K": model.K * 2.0, "initial": SteadyStart()},
    ):
        assert mf6.rerun(base, dataclasses.replace(model, **changes), base.call) is None
    rebuilt = solve(
        dataclasses.replace(model, K22=model.K * 0.5),
        "modflow6",
        base.options,
        base.call,
        previous=base,
    )
    assert "heads" in rebuilt.native
