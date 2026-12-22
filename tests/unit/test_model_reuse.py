"""The paths of the water on the ground, taken from a Model of the same ground or built again."""

from __future__ import annotations

import dataclasses
import os
import uuid
from pathlib import Path

import pytest

from hydromodpy.model import changed
from hydromodpy.pipeline.prepare import model_of, model_site_of, prepare
from tests.small_project import small


@pytest.fixture(scope="module")
def folder():
    root = Path(os.environ.get("HMP_TEST_SCRATCH_ROOT", Path.home() / ".cache/hmp-test-scratch"))
    made = root / uuid.uuid4().hex[:12]
    made.mkdir(parents=True)
    return made


CHANGES = {
    "a conductivity": ("model.K=3e-5", True),
    "a thickness": ("model.thickness=12.0", True),
    "a ground": ("site.synthetic.base_elevation=22", False),
    "a fixed head": (
        "model.boundaries.east=21.0",
        False,
    ),
}


@pytest.mark.parametrize("name", CHANGES)
def test_a_model_built_from_another_is_the_one_built_alone(folder, name):
    change, kept = CHANGES[name]
    before, prepared = prepare(small(folder)), prepare(small(folder, change))
    # the trials of a phase share the mesh of their case
    before = dataclasses.replace(before.model, grid=prepared.grid)
    site = model_site_of(prepared.site, prepared.ground)
    again = model_of(prepared.project, prepared.call, site, prepared.grid, prepared.step, before)
    assert changed(prepared.model, again) == set()
    assert (again.descent is before.descent) is kept
