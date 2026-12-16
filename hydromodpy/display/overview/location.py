"""Where the catchment card of a site is: the latest sealed run of the site that drew it.

A prepare run with ``[overview]`` draws the card of its catchment into
``runs/<run>/figures/``, its page into ``runs/<run>/report/``, and seals the table
``data_inventory``. The report of a simulation reads the card of its site from
the latest such run of the project, whatever its name. A run sealed by the
``overview`` mode of 2.0.2 and earlier holds the same table and is found the
same way.
"""

from __future__ import annotations

import json
from pathlib import Path

from hydromodpy.core.state.layout import runs_dir_for
from hydromodpy.results.storage.contract import RUN_MANIFEST_FILENAME, TABLES_DIRNAME


def card_run_dir(project_root: Path, site: str) -> Path | None:
    """Return the latest sealed run of *site* that drew the card, or None.

    A run counts when it holds ``tables.parquet/data_inventory.parquet`` and its
    seal names *site*. The latest is the one sealed last.
    """
    found: list[tuple[str, Path]] = []
    for run_dir in sorted(runs_dir_for(Path(project_root)).glob("*")):
        manifest = run_dir / RUN_MANIFEST_FILENAME
        if not (run_dir / TABLES_DIRNAME / "data_inventory.parquet").is_file():
            continue
        if not manifest.is_file():
            continue
        seal = json.loads(manifest.read_text(encoding="utf-8"))
        named = (seal.get("site") or {}).get("name") or seal.get("identity", {}).get("site")
        if named == site:
            found.append((str(seal.get("sealed_at") or ""), run_dir))
    return max(found)[1] if found else None


__all__ = ["card_run_dir"]
