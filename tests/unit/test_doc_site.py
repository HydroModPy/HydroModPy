"""The site around the pages: the menu of the versions, the folders kept, and the old addresses."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

REPO = Path(__file__).parents[2]
_spec = importlib.util.spec_from_file_location("publish", REPO / "docs" / "publish.py")
publish = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(publish)


@pytest.mark.parametrize(
    ("name", "kept"),
    [
        ("main", True),
        ("dev", True),
        ("v1.0", True),
        ("v2.10.0", True),
        ("v2.1.0rc1", False),
        ("v2.0.0a4", False),
        ("assets", False),
    ],
)
def test_the_site_keeps_the_trunks_and_the_releases(name, kept):
    assert publish.is_kept(name) is kept


def test_the_root_of_the_site(scratch):
    online = {"main", "dev", "v2.9.0", "v1.0", "v2.0.0a4", "assets"}
    old = publish.write_root(scratch, "v2.10.0", online)
    menu = json.loads((scratch / "switcher.json").read_text())
    assert [entry["version"] for entry in menu] == ["main", "dev", "v2.10.0", "v2.9.0", "v1.0"]
    assert all({"name", "version", "url"} <= set(entry) for entry in menu)  # what the theme reads
    assert [entry["name"] for entry in menu if entry.get("preferred")] == ["main"]
    assert old == ["v2.0.0a4"]
    assert {"index.html", "404.html", "robots.txt", "CNAME"} <= {p.name for p in scratch.iterdir()}


def test_the_version_a_page_shows_is_given_by_the_deploy():
    read = 'os.environ.get("HMP_DOC_VERSION")'
    assert read in (REPO / "docs/source/conf.py").read_text(encoding="utf-8")
    workflow = (REPO / ".github/workflows/docs.yml").read_text(encoding="utf-8")
    assert "HMP_DOC_VERSION: ${{ github.ref_name }}" in workflow


def test_a_page_online_that_the_build_lost_is_named(scratch):
    (scratch / "index.html").touch()
    (scratch / "moved.html").touch()
    pages = "".join(f"<loc>{publish.SITE}/main/{p}</loc>" for p in ("", "moved.html", "gone.html"))
    assert publish.lost_pages(pages, scratch) == ["gone.html"]
    with pytest.raises(ValueError, match="no page"):
        publish.lost_pages("<html>moved</html>", scratch)
