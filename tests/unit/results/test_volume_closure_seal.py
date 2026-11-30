"""A run seals the volume closure it was given, in its manifest, its table and its README."""

from __future__ import annotations

from pathlib import Path

import pytest

from hydromodpy.results.catalog.indexer import rebuild_index
from hydromodpy.results.record.checks import VolumeClosureCheck
from hydromodpy.results.record.label import read_sealed_manifest
from hydromodpy.results.storage.run_facts import RunFacts
from hydromodpy.results.storage.sealing import seal_completed
from tests._helpers.run_stores import open_run_store

COMPUTED = VolumeClosureCheck(
    factor=1.127,
    source="computed",
    station="J301433001",
    window_start="2010-01-01",
    window_end="2020-12-31",
    n_days=4018,
    gauge_mm_per_year=563.0,
    forcing_mm_per_year=500.0,
)
WRITTEN = VolumeClosureCheck(factor=1.12, source="written")


@pytest.mark.parametrize("closure", [COMPUTED, WRITTEN, None], ids=["computed", "written", "none"])
def test_the_seal_carries_the_closure_of_the_facts(tmp_path: Path, closure) -> None:
    project = tmp_path / "workspace"
    store = open_run_store(project, "run", n_cells=2, n_layers=1, n_timesteps=2)
    store.facts.volume_closure = closure

    seal_completed(store)
    rebuild_index(project)

    seal = read_sealed_manifest(store.run_dir)
    assert seal.checks.volume_closure == closure
    assert RunFacts.from_manifest(seal).volume_closure == closure
    readme = (store.run_dir / "README.md").read_text(encoding="utf-8")
    assert ("forcing corrected" in readme) == (closure is not None)
