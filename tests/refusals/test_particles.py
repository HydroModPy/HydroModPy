"""Refusals of the particle tracking: one input per row, with its code and its sentence."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.solvers import mf6, mf6_prt, solve
from tests.unit.test_mf6_build import built, fixed_head, small_model


def flow_of(scratch: Path):
    """A built (not run) MODFLOW 6 simulation, the flow a transport follows."""
    model = small_model(nrow=1, ncol=5, boundaries=(fixed_head([0], 9.0),))
    return model, mf6.build(model, mf6.Options(name="m"), Call.local(scratch))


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
        ({"release_zone": "custom", "particle_cell_ids": [0, 99]}, "outside the mesh"),
        ({"release_zone": "river"}, "no cell"),  # the model holds no river
        ({"release_times": [0.0, 400.0]}, "the run ends at"),
        ({"release_times": [1.0 - 1.0e-9]}, "the run ends at"),  # under 1 ms before the end
    ],
)
def test_what_the_model_does_not_hold_is_refused(options, words, scratch):
    error = refused(options, scratch)
    assert error.code == "E405"
    assert words in str(error)


@pytest.mark.parametrize(
    ("options", "words"),
    [
        ({"track_dir": "backward"}, "modpath"),
        ({"write_track_csv": False, "write_track_binary": False}, "write_track_csv"),
        ({"release_zone": "custom"}, "particle_cell_ids"),
        ({"release_zone": "custom", "particle_cell_ids": []}, "particle_cell_ids"),
        ({"release_zone": "bogus"}, "release_zone"),
        ({"track_dir": "sideways"}, "track_dir"),
        ({"no_such_key": 1}, "no_such_key"),
        ({"track_time_step": 5.0}, "stop_time"),
        ({"track_times": [-5.0]}, "track_times"),
        ({"release_times": []}, "release_times"),
        ({"release_times": [-1.0]}, "release_times"),
        ({"release_times": [10.0], "stop_time": 5.0}, "release before it"),
    ],
)
def test_options_prt_cannot_honor_are_refused_before_the_flow_is_solved(options, words):
    with pytest.raises(ValidationError, match=words):
        mf6_prt.Options.model_validate(options)


def test_a_custom_cell_without_an_active_layer_is_refused(scratch):
    model, flow = flow_of(scratch)
    idomain = np.ones((1, 5), dtype=np.int32)
    idomain[0, 2] = 0
    import dataclasses

    model = dataclasses.replace(model, column=dataclasses.replace(model.column, idomain=idomain))
    options = mf6_prt.Options.model_validate({"release_zone": "custom", "particle_cell_ids": [2]})
    with pytest.raises(SolverError) as caught:
        solve(model, mf6_prt, options, Call.local(scratch), upstream=(flow,), build_only=True)
    assert caught.value.code == "E405"
    assert "no active layer" in str(caught.value)
