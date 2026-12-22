"""The profile of a run: the time of each step as horizontal bars.

One test solves the small project of `tests.small_project` with its clock on, like
`hmp run --profile`, and reads the profile the run kept. The other writes a profile by hand in the
run folder of `tests.unit.run_folders`, with nested spans and a counter, so every number the
figure draws is known: bars of 2.0, 0.5 and 3.0 s, a counter of 1500, a total of 5.0 s (the steps
of depth 0 only, the nested ones are parts of their parent), so shares of 40, 10 and 60 %, and a
peak memory of 123 MB.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from hydromodpy.call import Call, Clock
from hydromodpy.errors import DisplayError
from hydromodpy.figures import profiles
from hydromodpy.pipeline.run import run
from hydromodpy.runs.run import Run
from tests.small_project import small
from tests.unit.run_folders import make_run


@pytest.fixture(scope="module")
def scratch_dir() -> Path:
    """A folder on disk under HMP_TEST_SCRATCH_ROOT, shared by the tests of this file."""
    root = Path(os.environ.get("HMP_TEST_SCRATCH_ROOT", Path.home() / ".cache/hmp-test-scratch"))
    made = root / (uuid.uuid4().hex[:12] + "-fig")
    made.mkdir(parents=True)
    return made


ROWS = [
    # path, depth, count, total_s, max_s, n
    ("build", 0, 1, 2.0, 2.0, None),
    ("build/mesh", 1, 2, 0.5, 0.3, 40.0),
    ("solve", 0, 1, 3.0, 3.0, None),
    ("solve/newton", 1, None, None, None, 1500.0),
]


@pytest.fixture(scope="module")
def solved(scratch_dir: Path) -> Run:
    """The small project solved with its clock on, as `hmp run --profile` does."""
    root = scratch_dir / "solved"
    project = small(root)
    return run(project, Call.local(project.root, clock=Clock(on=True)))


@pytest.fixture(scope="module")
def hand_made(scratch_dir: Path) -> Run:
    """A sealed run folder with a profile written by hand."""
    run = make_run(scratch_dir / "hand")
    table = pd.DataFrame(
        ROWS, columns=["path", "depth", "count", "total_s", "max_s", "n"]
    ).sort_values("path", ignore_index=True)
    table.attrs["max_rss_mb"] = 123.0
    table.to_parquet(run.path / "profile.parquet")
    return run


def test_a_run_solved_with_a_clock_keeps_its_profile(solved: Run):
    assert (solved.path / "profile.parquet").is_file()
    table = solved.profile()
    assert {"path", "depth", "count", "total_s", "max_s", "n", "share"} <= set(table.columns)
    assert "max_rss_mb" in table.attrs
    assert (table["total_s"] > 0).any()


def test_the_bars_are_the_times_of_the_steps_with_their_share(hand_made: Run):
    fig = profiles.profile(hand_made)
    assert len(fig.axes) == 1
    ax = fig.axes[0]
    assert len(ax.patches) == 4
    assert sorted(round(patch.get_width(), 6) for patch in ax.patches) == [0.0, 0.5, 2.0, 3.0]
    labels = sorted(tick.get_text() for tick in ax.get_yticklabels())
    assert labels == [
        "    mesh",
        "    newton",
        "build",
        "solve",
    ]  # children indented under their parent
    texts = [text.get_text() for text in ax.texts]
    assert "10.0 %   x40" in texts  # build/mesh: 0.5 s of 5.0 s, counted 40 times
    assert "40.0 %" in texts  # build: 2.0 of 5.0
    assert "60.0 %" in texts  # solve: 3.0 of 5.0
    assert "0.0 %   x1500" in texts  # the counter alone: no time, 1500 iterations
    assert ax.get_title(loc="right") == "total 5.00 s"
    assert any("peak memory 123 MB" in text.get_text() for text in ax.texts)
    assert ax.get_xlabel() == "Time (s)"


def test_a_run_without_a_profile_is_refused(scratch_dir: Path):
    run = make_run(scratch_dir / "no_profile")
    with pytest.raises(DisplayError, match="kept no profile") as refused:
        profiles.profile(run)
    assert refused.value.code == "E700"
    assert "--profile" in refused.value.message


def test_the_solved_run_draws_its_own_profile(solved: Run):
    fig = profiles.profile(solved)
    table = solved.profile()
    ax = fig.axes[0]
    assert len(ax.patches) == len(table)
    assert np.allclose(
        sorted(patch.get_width() for patch in ax.patches), sorted(table["total_s"].to_numpy(float))
    )
    assert any("peak memory" in text.get_text() for text in ax.texts)
