"""`make redirects`, and what the build says of a TOML block, on pages written for the test."""

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

DOCS = Path(__file__).resolve().parents[2] / "docs"
BODY = "# A page\n\nOne line.\n\nAnother line.\n"


@pytest.fixture
def site(tmp_path):
    """A committed site of three pages, `old/b` leading to `guides/b`."""
    source = tmp_path / "docs" / "source"
    for name in ("guides/a", "guides/b", "guides/c"):
        page = source / f"{name}.md"
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text(f"{BODY}\nThe text of {name}.\n", encoding="utf-8")
    (source / "redirects.txt").write_text("# old new\nold/b guides/b\n", encoding="utf-8")
    shutil.copy(DOCS / "pages.py", tmp_path / "docs")
    who = ["-c", "user.name=t", "-c", "user.email=t@example.org", "-c", "core.hooksPath=/dev/null"]
    for words in (["init", "-q"], ["add", "docs"], [*who, "commit", "-qm", "docs: pages"]):
        subprocess.run(["git", *words], cwd=tmp_path, check=True)
    return source


def redirects(source, *words):
    tool = [sys.executable, str(source.parent / "pages.py"), "redirects", *words]
    done = subprocess.run(tool, capture_output=True, text=True)
    return done.returncode, done.stdout + done.stderr


def test_a_moved_page_gets_its_line_and_the_older_lines_follow(site):
    (site / "results").mkdir()
    (site / "guides/b.md").rename(site / "results/b.md")
    assert redirects(site, "--check")[0] == 1
    assert redirects(site)[0] == 0
    lines = (site / "redirects.txt").read_text(encoding="utf-8").splitlines()
    assert lines == ["# old new", "old/b results/b", "guides/b results/b"]
    assert redirects(site, "--check")[0] == 0


def test_a_renamed_and_edited_page_is_found_by_its_text(site):
    text = (site / "guides/a.md").read_text(encoding="utf-8")
    (site / "guides/a.md").unlink()
    (site / "guides/z.md").write_text(text + "\nOne more line.\n", encoding="utf-8")
    assert redirects(site)[0] == 0
    assert "guides/a guides/z" in (site / "redirects.txt").read_text(encoding="utf-8")


def test_a_deleted_page_is_named_until_its_line_is_written(site):
    (site / "guides/c.md").unlink()
    code, said = redirects(site)
    assert code == 1 and "guides/c was deleted" in said
    with (site / "redirects.txt").open("a", encoding="utf-8") as file:
        file.write("guides/c guides/a\n")
    assert redirects(site)[0] == 0


def test_a_deleted_page_that_older_lines_lead_to_is_named(site):
    (site / "guides/b.md").unlink()
    code, said = redirects(site)
    assert code == 1 and "the line of old/b leads to guides/b" in said


def extension(name):
    pytest.importorskip("sphinx")
    spec = importlib.util.spec_from_file_location(name, DOCS / "source/_ext" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("block", "line", "said"),
    [
        ('```toml\n[model]\nthicknes = "30 m"\n```', 5, "did you mean thickness"),
        ('```toml\n[model]\nK = "5e-5 m/z"\n```', 5, "K"),
        ("```toml\n[modle]\nK = 1e-5\n```", 4, "did you mean model"),
        ('```toml\n[model]\nK = "5e-5 m/s"\n```', None, None),
        ("```toml other-file\n[modle]\nK = 1\n```", None, None),
        ('```toml\n[data.groundwater_level]\npath = "a.csv"\nstart = 2001-01-01\n```', None, None),
        ('```toml\n[data.groundwater_level]\npath = "a.csv"\nunti = "m"\n```', 6, "mean unit"),
    ],
)
def test_a_toml_block_is_checked_with_its_line(block, line, said):
    problems = extension("blocks").on_page(f"# A page\n\n{block}\n")
    if line is None:
        assert problems == []
    else:
        assert [at for at, _ in problems] == [line] and said in problems[0][1]


def test_the_symbols_of_the_site_have_no_problem():
    notation = extension("notation")
    assert notation.problems(notation.load(str(DOCS / "source"))) == []
