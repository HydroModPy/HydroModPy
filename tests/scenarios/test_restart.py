"""A run started from the last state of another: the prior head reaches its Model.

`tests/scenarios/test_run_chain.py` already plays a run that starts from another one and
refuses a name that is no run. Here: the Model of the resumed run carries the prior state
the earlier run left, and a prior head that does not fit the cells of this run is refused.
"""

from __future__ import annotations

import numpy as np
import pytest

from hydromodpy.errors import ConfigError
from hydromodpy.model.initial import PriorState
from hydromodpy.pipeline.prepare import prepare
from hydromodpy.pipeline.run import run
from hydromodpy.runs.restart import state_of
from tests.small_project import small


def test_the_prior_state_of_a_run_reaches_the_model_of_the_next(scratch):
    first = run(small(scratch))
    child = prepare(small(scratch, 'run.name="child"', 'model.initial={run="small"}'))
    prior = child.model.initial
    assert isinstance(prior, PriorState)
    np.testing.assert_array_equal(prior.head, state_of(first).head)
    assert prior.run_id == first.run_id


def test_a_prior_head_that_does_not_fit_the_mesh_is_refused(scratch):
    run(small(scratch))
    with pytest.raises(ConfigError, match="start from a run on the same mesh"):
        prepare(
            small(
                scratch,
                'run.name="child"',
                "site.synthetic={size=[1000, 1000], cells=[20, 20], shape='linear', base_elevation=20, right_to_left_amplitude=5}",
                'model.initial={run="small"}',
            )
        )
