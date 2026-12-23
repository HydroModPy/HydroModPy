"""`import hydromodpy` stays fast and leaves the heavy libraries to the functions that need them."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

HEAVY = ["flopy", "pandas", "zarr", "pydantic"]
LIMIT_S = 0.5


def import_times() -> dict[str, float]:
    """Cumulative import time in seconds of each module, from `python -X importtime`."""
    # a PROJ_DATA of the machine makes the import choose a database, which loads pyproj
    clean = {k: v for k, v in os.environ.items() if k not in ("PROJ_DATA", "PROJ_LIB")}
    proc = subprocess.run(
        [sys.executable, "-X", "importtime", "-c", "import hydromodpy"],
        capture_output=True,
        text=True,
        check=True,
        env=clean,
        timeout=120,
    )
    times = {}
    for line in proc.stderr.splitlines():
        if not line.startswith("import time:") or "cumulative" in line:
            continue
        _, cumulative, name = (
            part.strip() for part in line.removeprefix("import time:").split("|")
        )
        times[name] = int(cumulative) / 1e6
    return times


@pytest.fixture(scope="module")
def times() -> dict[str, float]:
    import_times()  # a first run fills the bytecode caches
    return import_times()


def test_import_stays_under_the_limit(times):
    assert times["hydromodpy"] < LIMIT_S


@pytest.mark.parametrize("name", HEAVY)
def test_a_heavy_library_is_not_imported(times, name):
    loaded = sorted(m for m in times if m == name or m.startswith(name + "."))
    assert loaded == [], f"`import hydromodpy` imports {loaded[:3]}, move it inside a function"
