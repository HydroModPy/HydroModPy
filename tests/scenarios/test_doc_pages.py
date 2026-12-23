"""The Python blocks of the documentation run as written, each page in a folder of its own.

A page says in its front matter how it is played, so a page is added or deleted without a change
here:

    ---
    run: starter
    ---

`run` is a word of FOLDERS, or `never, <the reason>`. A page whose blocks need two folders gives a
list, one word per block. Two more keys serve a few pages: `run-save: refine.toml` writes the first
block of that language in the folder before the page is played, and `run-replace: [old, new]` plays
the page with one text changed.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import textwrap
from functools import cache
from pathlib import Path

import pytest
import yaml

from hydromodpy.api.examples import starter
from hydromodpy.errors import nearest

REPO = Path(__file__).parents[2]
SOURCE = REPO / "docs" / "source"
KEYS = ("run", "run-save", "run-replace")
LANGUAGES = {".py": "python", ".toml": "toml"}


def blocks(page: str, language: str) -> list[str]:
    """The code blocks of a page in one language, without the indent of a list."""
    text = (SOURCE / f"{page}.md").read_text(encoding="utf-8")
    fence = rf"^( *)```{language}\n(.*?)^\1```$"
    return [textwrap.dedent(m[2]) for m in re.finditer(fence, text, re.MULTILINE | re.DOTALL)]


def front(page: str) -> dict:
    """The front matter of a page."""
    text = (SOURCE / f"{page}.md").read_text(encoding="utf-8")
    found = re.match(r"---\n(.*?)^---\n", text, re.MULTILINE | re.DOTALL)
    return (yaml.safe_load(found[1]) or {}) if found else {}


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


# -- the folders a page can ask for: each writes one, and gives the lines played before the page ----


def empty(folder: Path, page: str) -> str:
    """Nothing: the page needs no file."""
    return ""


def a_starter(folder: Path, page: str) -> str:
    """The project `hmp init` writes."""
    starter(folder)
    return ""


def windows(folder: Path, page: str) -> str:
    """The starter with the first TOML block of the page, whose keys go in [run]."""
    file = starter(folder)
    file.write_text(file.read_text().replace("[run]\n", blocks(page, "toml")[0], 1))
    return ""


def plan(folder: Path, page: str) -> str:
    """The starter once run, then its campaign with the first TOML block of the page."""
    file = starter(folder)
    hmp(folder, "run", "project.toml")
    (folder / "sites.csv").write_text("site\ndemo\n")
    file.write_text(file.read_text() + blocks(page, "toml")[0])
    hmp(folder, "campaign", "project.toml")
    return ""


def example(folder: Path, number: str, cell_size: str = "150 m") -> None:
    """The project of an example on large cells, without its figures, its data read in place."""
    (project,) = (REPO / "examples" / "projects").glob(f"{number}_*/project.toml")
    text = project.read_text(encoding="utf-8")
    text = text.partition("[figures]")[0]
    text = text.replace("../../data", (REPO / "examples" / "data").as_posix())
    text = re.sub(r'\[mesh\]\ncell_size = ".*"\n', "", text)
    # a page reads the network traced on the DEM
    text = text.replace("[site]\n", '[site]\nstreams = { threshold = "0.5 km2" }\n', 1)
    text += f'\n[mesh]\ncell_size = "{cell_size}"\n'
    (folder / "project.toml").write_text(text, encoding="utf-8")


def example_04(folder: Path, page: str) -> str:
    """The project of example 04, before its run."""
    example(folder, "04")
    return ""


def example_04_run(folder: Path, page: str) -> str:
    """Example 04 once run, in `runs/nancon_intermittence_mf6`, open under the name `run`."""
    example(folder, "04")
    hmp(folder, "run", "project.toml")
    return 'import hydromodpy as hmp\nrun = hmp.runs.open("runs/nancon_intermittence_mf6")\n'


def example_13(folder: Path, page: str) -> str:
    """The project of example 13, before its calibration."""
    example(folder, "13")
    return ""


FOLDERS = {
    "empty": empty,
    "starter": a_starter,
    "windows": windows,
    "plan": plan,
    "example-04": example_04,
    "example-04-run": example_04_run,
    "example-13": example_13,
}


# -- what the pages say ----------------------------------------------------------------------------


@cache
def with_python() -> list[str]:
    pages = sorted(p.relative_to(SOURCE).with_suffix("").as_posix() for p in SOURCE.rglob("*.md"))
    return [page for page in pages if blocks(page, "python")]


def words_of(page: str) -> list[str]:
    """The folder of each script of a page: one word for the page, or one per block."""
    said = front(page).get("run")
    return [str(word) for word in said] if isinstance(said, list) else [str(said or "")]


def is_played(page: str) -> bool:
    return not words_of(page)[0].startswith("never")


def fault_of(page: str) -> str:
    """What is wrong in the front matter of a page with Python, "" when it can be played."""
    said, words, known = front(page), words_of(page), ", ".join(FOLDERS)
    wrong = [key for key in said if key.startswith("run") and key not in KEYS]
    if wrong:
        return f"has no key {wrong[0]!r}{nearest(wrong[0], KEYS)}"
    if not words[0]:
        return f"has a Python block: say how to play it, `run: starter` for instance ({known})"
    if words[0].startswith("never"):
        return "" if words[0].partition(",")[2].strip() else "needs its reason, `run: never, ...`"
    if unknown := [word for word in words if word not in FOLDERS]:
        return f"asks for the folder {unknown[0]!r}{nearest(unknown[0], FOLDERS)}"
    if len(words) > 1 and len(words) != len(blocks(page, "python")):
        return f"gives {len(words)} folders for {len(blocks(page, 'python'))} Python blocks"
    saved = said.get("run-save")
    if saved and not blocks(page, LANGUAGES.get(Path(saved).suffix, "none")):
        return f"saves {saved}, and has no block of that language"
    changed = said.get("run-replace")
    if changed and changed[0] not in "\n".join(blocks(page, "python")):
        return f"replaces {changed[0]!r}, which it does not write"
    return ""


def test_every_page_with_python_says_how_it_is_played():
    faults = {page: fault_of(page) for page in with_python()}
    assert not any(faults.values()), "\n".join(f"{p}.md {f}" for p, f in faults.items() if f)


@pytest.mark.binary
@pytest.mark.parametrize("page", [page for page in with_python() if is_played(page)])
def test_the_blocks_of_a_page_run(scratch, page):
    assert not fault_of(page), f"{page}.md {fault_of(page)}"
    said, words = front(page), words_of(page)
    code = blocks(page, "python")
    for word, script in zip(words, code if len(words) > 1 else ["\n".join(code)], strict=True):
        folder = scratch / word
        folder.mkdir()
        before = FOLDERS[word](folder, page)
        if saved := said.get("run-save"):
            (folder / saved).write_text(blocks(page, LANGUAGES[Path(saved).suffix])[0])
        if changed := said.get("run-replace"):
            script = script.replace(*changed)
        play(folder, before + script)
