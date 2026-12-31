"""Long files are cut in sections by `# %% title` lines, which an editor lists and jumps between."""

from __future__ import annotations

import ast
import re
from itertools import pairwise
from pathlib import Path

ROOT = Path(__file__).parents[2] / "hydromodpy"

LONG_FILE = 600  # lines from which a file needs sections
LONG_SECTION = 600  # lines a section with several definitions stays under
MARKER = re.compile(r"# %% \S.*")
BANNER = re.compile(r"# ?(%%|[-=]{2,})")


def _problems(text: str) -> list[str]:
    lines = text.splitlines()
    marks = [i for i, line in enumerate(lines, 1) if MARKER.fullmatch(line)]
    found = [
        f"line {i}: write `# %% title`"
        for i, line in enumerate(lines, 1)
        if BANNER.match(line) and i not in marks
    ]
    titles = [lines[i - 1] for i in marks]
    found += [
        f"`{title}` is written twice" for title in sorted({*titles}) if titles.count(title) > 1
    ]
    if len(lines) > LONG_FILE and not marks:
        found.append(f"{len(lines)} lines and no section")
    body = ast.parse(text).body
    for start, end in pairwise([*marks, len(lines) + 1]):
        inside = [node for node in body if start < node.lineno < end]
        if not inside:
            found.append(f"line {start}: an empty section")
        definitions = [n for n in inside if isinstance(n, ast.FunctionDef | ast.ClassDef)]
        if end - start > LONG_SECTION and len(definitions) > 1:
            found.append(f"line {start}: a section of {end - start} lines")
    return found


def test_a_long_file_is_cut_in_sections():
    wrong = {
        path.relative_to(ROOT).as_posix(): problems
        for path in sorted(ROOT.rglob("*.py"))
        if (problems := _problems(path.read_text(encoding="utf-8")))
    }
    assert wrong == {}


def test_the_check_sees_each_fault():
    assert _problems("x = 1\n" * (LONG_FILE + 1)) == [f"{LONG_FILE + 1} lines and no section"]
    assert _problems("# -- the grid ----\nx = 1\n") == ["line 1: write `# %% title`"]
    assert _problems("# %% a\n# %% b\nx = 1\n") == ["line 1: an empty section"]
    assert _problems("# %% a\nx = 1\n# %% a\ny = 1\n") == ["`# %% a` is written twice"]
    long = "# %% a\ndef f(): ...\n" + "\n" * LONG_SECTION + "def g(): ...\n"
    assert _problems(long) == [f"line 1: a section of {LONG_SECTION + 3} lines"]
