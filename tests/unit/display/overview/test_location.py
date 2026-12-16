"""The card of a site: the latest sealed run of that site that holds ``data_inventory``.

Its name does not count, so a prepare run and a run sealed by the old ``overview``
mode are found the same way. A run of another site, a run without the table and a
run without a seal are not cards.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hydromodpy.display.overview.location import card_run_dir

pytestmark = pytest.mark.fast


def _run(root: Path, name: str, *, site: str, sealed_at: str | None, table: bool = True) -> Path:
    run = root / "runs" / name
    (run / "tables.parquet").mkdir(parents=True)
    if table:
        (run / "tables.parquet" / "data_inventory.parquet").write_bytes(b"")
    if sealed_at is not None:
        seal = {"sealed_at": sealed_at, "site": {"name": site}}
        (run / "manifest.json").write_text(json.dumps(seal), encoding="utf-8")
    return run


def test_the_latest_card_of_the_site_whatever_its_name(tmp_path: Path) -> None:
    _run(tmp_path, "nancon", site="nancon", sealed_at="2026-12-01T10:00:00Z")
    latest = _run(tmp_path, "card", site="nancon", sealed_at="2026-12-16T10:00:00Z")
    _run(tmp_path, "other", site="semnon", sealed_at="2026-12-20T10:00:00Z")
    _run(tmp_path, "plain", site="nancon", sealed_at="2026-12-21T10:00:00Z", table=False)
    _run(tmp_path, "running", site="nancon", sealed_at=None)

    assert card_run_dir(tmp_path, "nancon") == latest


def test_no_card_for_a_site_without_one(tmp_path: Path) -> None:
    _run(tmp_path, "card", site="nancon", sealed_at="2026-12-16T10:00:00Z")

    assert card_run_dir(tmp_path, "semnon") is None
    assert card_run_dir(tmp_path / "empty", "nancon") is None
