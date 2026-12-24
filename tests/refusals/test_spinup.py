"""Refusals of the mode `spinup`, one input per row. Nothing is run."""

from __future__ import annotations

import pytest

from hydromodpy.errors import ConfigError
from hydromodpy.pipeline.spinup import spinup
from tests.small_project import small


@pytest.mark.parametrize(
    ("sets", "code", "word"),
    [
        ((), "E101", 'first_period = "transient"'),
        (('run.regime="steady"', "model.recharge.values=[1.0]"), "E101", 'regime = "transient"'),
        (('run.first_period="transient"', 'run.spinup.start="2001/13/01"'), "E101", "2001/13/01"),
    ],
)
def test_spinup_refuses(scratch, sets, code, word):
    with pytest.raises(ConfigError) as caught:
        spinup(small(scratch, *sets))
    assert caught.value.code == code
    assert word in str(caught.value)
    assert not (scratch / "runs").exists()
