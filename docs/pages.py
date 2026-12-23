"""What a writer of pages runs, called by `make redirects` and `make check`.

    python docs/pages.py redirects            # a moved page gets its line in redirects.txt
    python docs/pages.py redirects --check    # says what is missing, writes nothing
    python docs/pages.py check                # all that CI runs on a page and that is installed

A page is moved or deleted against `--base`, a commit of git, HEAD when it is not given.
"""

from __future__ import annotations

import argparse
import difflib
import shutil
import subprocess
import sys
from pathlib import Path

DOCS = Path(__file__).resolve().parent
SOURCE = DOCS / "source"
REDIRECTS = SOURCE / "redirects.txt"
SUFFIXES = (".md", ".rst")
ALIKE = 0.5
"""Share of the lines a page renamed and edited still has in common with the old one."""


def git(*words: str) -> str:
    done = subprocess.run(["git", *words], cwd=DOCS, capture_output=True, text=True)
    if done.returncode:
        raise SystemExit(f"git {' '.join(words)}: {done.stderr.strip()}")
    return done.stdout


def pages_on_disk() -> dict[str, Path]:
    files = (p for p in sorted(SOURCE.rglob("*")) if p.suffix in SUFFIXES)
    return {p.relative_to(SOURCE).with_suffix("").as_posix(): p for p in files}


def pages_at(base: str) -> dict[str, str]:
    """The pages of a commit, and how git names each file."""
    files = git("ls-tree", "-r", "--name-only", base, "--", "source").splitlines()
    names = (Path(f).relative_to("source") for f in files if Path(f).suffix in SUFFIXES)
    return {name.with_suffix("").as_posix(): f"source/{name.as_posix()}" for name in names}


def redirect_lines() -> dict[str, str]:
    """Each old address and the page it leads to."""
    lines = REDIRECTS.read_text(encoding="utf-8").splitlines()
    return dict(line.split() for line in lines if line.strip() and not line.startswith("#"))


def retarget(found: dict[str, str]) -> None:
    """Send the lines that led to a moved page to its new place."""
    lines = REDIRECTS.read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        words = line.split()
        if len(words) == 2 and words[0] != "#" and words[1] in found:
            lines[i] = f"{words[0]} {found[words[1]]}"
    REDIRECTS.write_text("\n".join(lines) + "\n", encoding="utf-8")


def new_place(old: str, before: str, fresh: dict[str, str]) -> str | None:
    """Where a page went: the new page of its name, else the one most like it."""
    same = [page for page in fresh if page.rpartition("/")[2] == old.rpartition("/")[2]]
    if len(same) == 1:
        return same[0]
    share = {
        page: difflib.SequenceMatcher(None, before.splitlines(), text.splitlines()).ratio()
        for page, text in fresh.items()
    }
    best = max(share, key=share.__getitem__, default=None)
    return best if best is not None and share[best] >= ALIKE else None


def redirects(base: str, check: bool) -> int:
    """Write the line of each page moved since `base`, and name the ones deleted."""
    here, there = pages_on_disk(), pages_at(base)
    lost = sorted(there.keys() - here.keys() - redirect_lines().keys())
    fresh = {p: here[p].read_text(encoding="utf-8") for p in here.keys() - there.keys()}
    moved = {old: new_place(old, git("show", f"{base}:./{there[old]}"), fresh) for old in lost}
    found = {old: new for old, new in moved.items() if new is not None}
    if found and not check:
        retarget(found)
        with REDIRECTS.open("a", encoding="utf-8") as file:
            file.writelines(f"{old} {new}\n" for old, new in found.items())
    for old, new in moved.items():
        if new is None:
            print(f"{old} was deleted: write `{old} <a page that exists>` in {REDIRECTS.name}")
        elif check:
            print(f"{old} is now {new}: run `make redirects`")
        else:
            print(f"wrote `{old} {new}` in {REDIRECTS.name}")
    stale = {old: new for old, new in redirect_lines().items() if new not in here}
    for old, new in stale.items():
        if new not in found:
            print(f"the line of {old} leads to {new}, which is gone: write another page there")
    return 1 if stale or any(new is None or check for new in moved.values()) else 0


def check(base: str, page: str, built: Path) -> int:
    """The jobs of docs.yml and the page tests, one after the other, then what failed."""
    root = DOCS.parent
    written = [str(p.relative_to(root)) for p in pages_on_disk().values() if p.suffix == ".md"]
    played = ["-k", page] if page else []
    python = sys.executable
    steps = {
        "strict build": ["make", "-C", str(DOCS), "html-strict", f"BUILDDIR={built}"],
        "redirects": [python, str(DOCS / "pages.py"), "redirects", "--check", "--base", base],
        "Python blocks": [python, "-m", "pytest", "tests/scenarios/test_doc_pages.py", "-q", *played],
        "typos": ["typos", "docs/source", "README.md", "CONTRIBUTING.md", "SECURITY.md"],
        "vale": ["vale", "--minAlertLevel=warning", *written, "README.md"],
    }  # fmt: skip
    ended = {}
    for name, words in steps.items():
        print(f"== {name}", flush=True)
        if shutil.which(words[0]) is None:
            ended[name] = f"not run, {words[0]} is not installed, CI runs it"
        else:
            done = subprocess.run(words, cwd=root).returncode
            ended[name] = f"failed ({done})" if done else "passed"
    ended["addresses online"] = "not run, CI runs `python docs/publish.py links` on its build"
    print("\n" + "\n".join(f"{name:18}{said}" for name, said in ended.items()))
    return 1 if any(said.startswith("failed") for said in ended.values()) else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("verb", choices=("redirects", "check"))
    parser.add_argument("--base", default="HEAD", help="commit the pages are compared with")
    parser.add_argument("--check", action="store_true", help="write nothing")
    parser.add_argument("--page", default="", help="play the Python blocks of one page only")
    parser.add_argument("--built", type=Path, default=DOCS / "build", help="folder of the build")
    args = parser.parse_args()
    if args.verb == "redirects":
        return redirects(args.base, args.check)
    return check(args.base, args.page, args.built.resolve())


if __name__ == "__main__":
    sys.exit(main())
