"""The Python blocks of the documentation run as written, page after page, in the folder they name.

A row of FOLDERS is a folder and the pages played in it, in order, because a page may read the run
of the one before. `page#2` is the second Python block of a page whose blocks name two folders. A new page with a Python block fails the last test until it has its row, or its
reason in NOT_PLAYED.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path

import pytest

from hydromodpy.api.examples import starter

REPO = Path(__file__).parents[2]
SOURCE = REPO / "docs" / "source"


def blocks(page: str, language: str) -> list[str]:
    """The code blocks of a page in one language, without the indent of a list."""
    text = (SOURCE / f"{page}.md").read_text(encoding="utf-8")
    fence = rf"^( *)```{language}\n(.*?)^\1```$"
    return [textwrap.dedent(m[2]) for m in re.finditer(fence, text, re.MULTILINE | re.DOTALL)]


def script(name: str) -> str:
    """The Python of a page, or of one block of it."""
    page, _, rank = name.partition("#")
    found = blocks(page, "python")
    return found[int(rank) - 1] if rank else "\n".join(found)


def play(folder: Path, code: str) -> None:
    """Run a script in a folder, as a reader does."""
    done = subprocess.run(
        [sys.executable, "-c", code],
        cwd=folder,
        env=os.environ | {"PYTHONPATH": os.pathsep.join([str(REPO), str(folder)])},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr[-3000:]


def hmp(folder: Path, *words: str) -> None:
    """Run a command of a page."""
    play(folder, f"import sys; from hydromodpy.cli.main import main; sys.exit(main({list(words)}))")


def in_windows(folder: Path) -> None:
    """The starter with the first block of the page, whose keys go in [run]."""
    file = starter(folder)
    lines = blocks("how-to/long-transient-runs-in-windows", "toml")[0]
    file.write_text(file.read_text().replace("[run]\n", lines, 1))


def planned(folder: Path) -> None:
    """The plan of experiments of the page, played."""
    file = starter(folder)
    hmp(folder, "run", "project.toml")
    (folder / "sites.csv").write_text("site\ndemo\n")
    file.write_text(file.read_text() + blocks("how-to/plan-and-score-experiments", "toml")[0])
    hmp(folder, "campaign", "project.toml")


def solver_beside(folder: Path) -> None:
    """The first block of the page, saved as the file it asks for."""
    (folder / "toy_darcy.py").write_text(blocks("contribute/add-a-solver", "python")[0])


def example(number: str, cell_size: str) -> Callable[[Path], None]:
    """The project of an example on large cells, without its figures, its data read in place."""

    def copy(folder: Path) -> None:
        (project,) = (REPO / "examples" / "projects").glob(f"{number}_*/project.toml")
        text = project.read_text(encoding="utf-8")
        text = text.partition("[figures]")[0]
        text = text.replace("../../data", (REPO / "examples" / "data").as_posix())
        text = re.sub(r'\[mesh\]\ncell_size = ".*"\n', "", text)
        # a page reads the network traced on the DEM
        text = text.replace("[site]\n", '[site]\nstreams = { threshold = "0.5 km2" }\n', 1)
        text += f'\n[mesh]\ncell_size = "{cell_size}"\n'
        (folder / "project.toml").write_text(text, encoding="utf-8")
        refine = blocks("how-to/write-calibration-phases", "toml")[0]
        (folder / "refine.toml").write_text(refine, encoding="utf-8")

    return copy


NOTHING = Path.exists  # the page needs no file

FOLDERS: dict[str, tuple[Callable, tuple[str, ...]]] = {
    "home": (NOTHING, ("index", "reference/python", "get-started/install")),
    "first_model": (NOTHING, ("get-started/first-model",)),
    "contribute": (
        NOTHING,
        (
            "contribute/add-a-boundary-condition",
            "contribute/add-a-calibration-method",
            "contribute/add-a-validation-case",
            "contribute/add-an-export",
            "contribute/serve-hydromodpy",
        ),
    ),
    "solver": (solver_beside, ("contribute/add-a-solver",)),
    "starter": (
        starter,
        (
            "how-to/change-a-forcing-during-a-run",
            "how-to/run-step-by-step",
            "how-to/profile-a-run",
            "how-to/follow-a-run",
        ),
    ),
    "windows": (in_windows, ("how-to/long-transient-runs-in-windows",)),
    "example_04": (
        example("04", "150 m"),
        (
            "get-started/example-04",
            "contribute/add-a-metric",
            "contribute/the-run-folder",
            "how-to/plan-and-score-experiments#2",
            "theory/exits/simulated-network",
            "theory/mesh",
        ),
    ),
    "example_13": (
        example("13", "150 m"),
        ("get-started/calibrate-k", "how-to/write-calibration-phases"),
    ),
    "plan": (planned, ("how-to/plan-and-score-experiments#1",)),
}

NOT_PLAYED = {
    "get-started/many-catchments": "its runs need years of data downloaded for real gauges",
}

# With Sy = 0.001 MODFLOW converges on the cells of the example, in three minutes, and not on the
# large cells of this test.
CHANGED = {"get-started/example-04": ("model4.Sy, 0.001", "model4.Sy, 0.01")}

OPENED = 'import hydromodpy as hmp\nrun = hmp.runs.open("runs/nancon_intermittence_mf6")\n'

BEFORE = {  # the blocks that go on with a run that is open
    "how-to/plan-and-score-experiments#2": "import hydromodpy as hmp\n",
    "theory/exits/simulated-network": OPENED,
    "theory/mesh": OPENED,
}


@pytest.mark.binary
@pytest.mark.parametrize("name", FOLDERS)
def test_the_blocks_of_a_page_run(scratch, name):
    prepare, pages = FOLDERS[name]
    prepare(scratch)
    for page in pages:
        code = script(page)
        if page in CHANGED:
            assert CHANGED[page][0] in code
            code = code.replace(*CHANGED[page])
        play(scratch, BEFORE.get(page, "") + code)


def test_every_page_with_python_is_played_or_says_why():
    pages = {p.relative_to(SOURCE).with_suffix("").as_posix() for p in SOURCE.rglob("*.md")}
    with_python = {page for page in pages if blocks(page, "python")}
    played = {page.partition("#")[0] for _, group in FOLDERS.values() for page in group}
    assert with_python == played | set(NOT_PLAYED)
