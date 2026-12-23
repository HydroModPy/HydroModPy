"""Refusals of the particle tracking: one input per row, with its code and its sentence."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.grid import Grid
from hydromodpy.mesh.regular import quad_grid
from hydromodpy.model import Model
from hydromodpy.model.boundaries import FixedHead
from hydromodpy.model.column import Column
from hydromodpy.model.initial import HeadRule
from hydromodpy.solvers import solve
from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.solvers.modflow6 import particles as mf6_prt
from hydromodpy.time import TimeAxis

START = np.datetime64("2003-01-01T00:00:00", "s")


def small_model(**changes) -> Model:
    """A flat five-cell strip of 5 m, K = 1e-4 m/s, held at 9 m on its west cell."""
    vertices, cells = quad_grid(1, 5, 10.0, 10.0, 0.0, 0.0)
    grid = Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(1, 5),
        crs="EPSG:2154",
    )
    n = 5
    model = Model(
        grid=grid,
        column=Column(
            ground=np.full(n, 10.0),
            top=np.full(n, 10.0),
            botm=np.full((1, n), 5.0),
            idomain=np.ones((1, n), dtype=np.int32),
        ),
        ground=np.full(n, 10.0),
        K=np.full((1, n), 1e-4),
        K33=None,
        Sy=np.full((1, n), 0.1),
        Ss=np.full((1, n), 1e-5),
        time=TimeAxis(
            start=START,
            ends=np.array([START + np.timedelta64(1, "D")], dtype="datetime64[s]"),
            steady=np.array([False]),
            nstp=np.ones(1, dtype=np.int64),
            tsmult=np.ones(1),
        ),
        recharge=np.full((1, n), 1e-8),
        initial=HeadRule("top"),
        boundaries=(
            FixedHead(
                "west", "west", np.zeros(1, dtype=np.int64), np.array([0]), np.array([[9.0]])
            ),
        ),
    )
    return dataclasses.replace(model, **changes) if changes else model


def flow_of(scratch: Path):
    """A built (not run) MODFLOW 6 simulation, the flow a transport follows."""
    model = small_model()
    return model, mf6.build(model, mf6.Options(), Call.local(scratch))


def refused(options: dict, scratch: Path) -> SolverError:
    """The error `solve` raises when it builds the transport with `options`."""
    model, flow = flow_of(scratch)
    with pytest.raises(SolverError) as caught:
        solve(
            model,
            mf6_prt,
            mf6_prt.Options.model_validate(options),
            Call.local(scratch),
            upstream=(flow,),
            build_only=True,
        )
    return caught.value


@pytest.mark.parametrize(
    ("options", "words"),
    [
        ({"release": "custom", "cells": [0, 99]}, "outside the mesh"),
        ({"release": "river"}, "no cell"),  # the model holds no river
        ({"release_times": ["0 days", "400 days"]}, "the run ends at"),
        ({"release_times": ["86399.9999 s"]}, "the run ends at"),  # under 1 ms before the end
    ],
)
def test_what_the_model_does_not_hold_is_refused(options, words, scratch):
    error = refused(options, scratch)
    assert error.code == "E405"
    assert words in str(error)


@pytest.mark.parametrize(
    ("options", "words"),
    [
        ({"write_track_csv": False, "write_track_binary": False}, "write_track_csv"),
        ({"release": "custom"}, "cells"),
        ({"release": "custom", "cells": []}, "cells"),
        ({"no_such_key": 1}, "no_such_key"),
        ({"track_time_step": "5 days"}, "stop_time"),
        ({"release_times": []}, "release_times"),
        ({"release_times": ["10 days"], "stop_time": "5 days"}, "release before it"),
        ({"release_times": [10.0]}, "write the unit"),
    ],
)
def test_options_prt_cannot_honor_are_refused_before_the_flow_is_solved(options, words):
    with pytest.raises(ValidationError, match=words):
        mf6_prt.Options.model_validate(options)


def test_a_custom_cell_without_an_active_layer_is_refused(scratch):
    model, flow = flow_of(scratch)
    idomain = np.ones((1, 5), dtype=np.int32)
    idomain[0, 2] = 0
    model = dataclasses.replace(model, column=dataclasses.replace(model.column, idomain=idomain))
    options = mf6_prt.Options.model_validate({"release": "custom", "cells": [2]})
    with pytest.raises(SolverError) as caught:
        solve(model, mf6_prt, options, Call.local(scratch), upstream=(flow,), build_only=True)
    assert caught.value.code == "E405"
    assert "no active layer" in str(caught.value)
