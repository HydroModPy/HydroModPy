"""Shared fixtures: a scratch folder on disk, and the family marker of each test."""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest

FAMILIES = {"unit", "scenarios", "refusals", "ports", "architecture", "validation", "regression"}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Tag each test with the family of its folder (unit, scenarios, ...)."""
    for item in items:
        parts = Path(str(item.fspath)).parts
        family = next((p for p in parts if p in FAMILIES), None)
        if family == "scenarios":
            item.add_marker(pytest.mark.scenario)
        elif family in {"unit", "refusals", "ports", "validation", "regression"}:
            item.add_marker(getattr(pytest.mark, family))


@pytest.fixture
def scratch() -> Path:
    """A fresh folder on disk under HMP_TEST_SCRATCH_ROOT (never /tmp, a RAM disk here)."""
    root = Path(
        os.environ.get("HMP_TEST_SCRATCH_ROOT", Path.home() / ".cache" / "hmp-test-scratch")
    )
    folder = root / uuid.uuid4().hex[:12]
    folder.mkdir(parents=True)
    return folder
