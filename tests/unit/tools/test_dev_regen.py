"""``python -m tools.dev regen`` finds and writes every stale generated file."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools import changes_changelog
from tools.dev import regen
from tools.dev.__main__ import main


def test_each_generated_file_has_one_label() -> None:
    labels = [item.label for item in regen.GENERATED]
    assert len(labels) == len(set(labels))


def test_the_check_of_this_tree_finds_nothing(capsys) -> None:
    main(["regen", "--check"])

    assert "follows the code" in capsys.readouterr().out


STALE_CHANGELOG = f"""# Changelog

## [Unreleased]

### Numbers

{changes_changelog.BEGIN}
- A line that no row of the register writes.
{changes_changelog.END}

## [v{{release}}] - 2026-12-01
"""


def test_a_stale_changelog_is_listed_then_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    release = changes_changelog.last_release(
        changes_changelog.CHANGELOG.read_text(encoding="utf-8")
    )
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(STALE_CHANGELOG.format(release=release), encoding="utf-8")
    monkeypatch.setattr(changes_changelog, "CHANGELOG", changelog)
    monkeypatch.setattr(regen, "_relative", lambda path: Path(path).name)

    with pytest.raises(SystemExit) as stopped:
        main(["regen", "--check"])
    assert stopped.value.code == 1
    assert "CHANGELOG.md  (Numbers block of the changelog)" in capsys.readouterr().err

    written, refused = regen.regenerate()

    assert (written, refused) == (["CHANGELOG.md"], [])
    assert "A line that no row" not in changelog.read_text(encoding="utf-8")
    assert regen.stale() == []
