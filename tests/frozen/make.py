"""Freeze what a format promises: the names of its fields, tables and keys, and one small run.

    python -m tests.frozen.make            # adds the names that are new, writes the run if there is none
    python -m tests.frozen.make --again    # writes both again, only before a format is published

`names.tsv` holds one line per name a run or a project file has ever carried, with its unit. A line is
never removed: a name that goes away gets its entry in `hydromodpy/changes.toml`, so an older run
still reads (`tests/architecture/test_frozen_formats.py`).
"""

from __future__ import annotations

import argparse
import json
import tempfile
import zipfile
from pathlib import Path

import numpy as np

from hydromodpy.fields import FIELDS, SERIES
from hydromodpy.store import FORMAT, TABLES, table_units

HERE = Path(__file__).resolve().parent
NAMES = HERE / "names.tsv"
LOOKED_AT = ("head", "water_table_depth", "budget_recharge", "drain_outflow_accumulated")
"""The fields of the frozen run whose values are written beside it."""


def names_of_today() -> dict[tuple[str, str], str]:
    """(kind, name) -> unit, for every name a run or a project file carries."""
    from hydromodpy.config.explain import every_key

    out = {("field", name): spec.units for name, spec in FIELDS.items()}
    out |= {("series", name): spec.units for name, spec in SERIES.items()}
    for table in TABLES:
        out["table", table] = ""
        out |= {("column", f"{table}.{c}"): unit for c, unit in table_units(table).items()}
    return out | {("key", key): "" for key in every_key()}


def names_written() -> dict[tuple[str, str], str]:
    """The names of `names.tsv`."""
    rows = [line.split("\t") for line in NAMES.read_text(encoding="utf-8").splitlines()[1:]]
    return {(kind, name): unit for kind, name, unit in rows}


def freeze_the_names(again: bool) -> None:
    known = names_written() if NAMES.is_file() and not again else {}
    lines = [f"{kind}\t{name}\t{unit}" for (kind, name), unit in (names_of_today() | known).items()]
    NAMES.write_text("kind\tname\tunit\n" + "\n".join(sorted(lines)) + "\n", encoding="utf-8")


def seen(run) -> dict:
    """What a reader of the frozen run must find: three numbers of some fields, one of a table."""
    out: dict = {"fields": {}}
    for name in LOOKED_AT:
        values = run.field(name).values
        out["fields"][name] = [
            float(np.nanmin(values)),
            float(np.nanmean(values)),
            float(np.nanmax(values)),
        ]
    recharge = run.table("budgets").query("term == 'budget_recharge' and zone_id == 'domain'")
    out["recharge_m3_s"] = recharge["flux_in"].tolist()
    out["discharge_m3_s"] = run.series("discharge").tolist()
    out["cells"] = run.grid().n_cells
    return out


def freeze_a_run(again: bool) -> None:
    """The small project of the tests, solved once and zipped, with what a reader must find in it."""
    from hydromodpy.pipeline.run import run as play
    from tests.small_project import small

    target = HERE / f"format_{FORMAT}.zip"
    if target.is_file() and not again:
        return
    with tempfile.TemporaryDirectory(dir=HERE) as folder:
        run = play(small(Path(folder)))
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(p for p in run.path.rglob("*") if p.is_file()):
                archive.write(path, path.relative_to(run.path.parent))
        text = json.dumps(seen(run), indent=1)
    (HERE / f"format_{FORMAT}.json").write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--again", action="store_true", help="write both again")
    asked = parser.parse_args()
    freeze_the_names(asked.again)
    freeze_a_run(asked.again)
