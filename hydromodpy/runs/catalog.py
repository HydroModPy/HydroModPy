"""Find the runs of a project, ask their tables, compare them, and make room on the disk.

    find("project", name="nancon", status="completed")
    query("project", "SELECT run_id, term, avg(flux_out) FROM budgets GROUP BY ALL")

There is no index. The folders of `runs/` say all there is to say, so nothing gets out of date, and a
run copied by hand into the project is found. A run never opens a file another one writes, so nothing
here takes a lock.

Free disk without losing a run with `purge`: the fields go, the project, the tables, the mesh and the
last state stay, and `hmp replay` gives the fields back. `trash` moves a run to the folder `trash/` of
the project, where `ls` shows it, and `restore` takes it back.
"""

from __future__ import annotations

import shutil
import warnings
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from hydromodpy.errors import HmpError, MeshError, NotFoundError, StoreError, UsageError
from hydromodpy.fields import FIELDS
from hydromodpy.io import write_document
from hydromodpy.runs.folder import now, outcome_of, sealed, stem_of
from hydromodpy.runs.identity import provenance_of
from hydromodpy.runs.label import label as label_of
from hydromodpy.runs.run import Run, open, refuse_unfinished
from hydromodpy.store import FORMAT, TABLES, arrow_schema

TRASH = "trash"
"""Folder of the trashed runs, beside `runs/` and out of `.hmp/`, which anyone may delete."""

STAMP = "%Y%m%dT%H%M%S"
"""Date of a trashed run, after the `@` of its folder. A run name holds no `@`."""


# -- find -------------------------------------------------------------------------------------


def find(
    root: Path | str,
    *,
    name: str | None = None,
    status: str | None = None,
    site: str | None = None,
    key: str | None = None,
    label: str | None = None,
) -> list[Run]:
    """The runs of a project, the newest first. `name` takes every version of a name, or a pattern
    (`nancon_*`). A folder that cannot be read is said in a warning and left out."""
    found = []
    for path in (Path(root) / "runs").glob("*/outcome.json"):
        folder = path.parent
        named = name is None or stem_of(folder.name) == name or fnmatch(folder.name, name)
        if not named:
            continue
        try:
            outcome = outcome_of(folder)
            run = Run(folder)
            keep = (
                (key is None or outcome["solution_key"] == key)
                and (status is None or run.status == status)
                and (site is None or site_of(run) == site)
                and (label is None or label_of(run).name == label)
            )
            if keep:
                found.append((outcome["started_at"], folder.name, run))
        except (HmpError, OSError, ValueError, KeyError) as error:
            warnings.warn(f"{folder} is left out: {error}", UserWarning, stacklevel=2)
    return [run for _, _, run in sorted(found, key=lambda row: row[:2], reverse=True)]


def site_of(run: Run) -> str | None:
    """The name of the site of a run."""
    return run.config().get("site", {}).get("name")


def table(runs: Iterable[Run]) -> pd.DataFrame:
    """One row per run: what it is, how far to trust it, what it weighs, its scores."""
    rows = []
    for run in runs:
        outcome, done = run.outcome(), sealed(run.path)
        manifest = run.manifest() if done else {"facts": {}, "content": {}}
        judged, started = label_of(run), pd.Timestamp(outcome["started_at"])
        ended = pd.Timestamp(outcome["ended_at"])  # NaT while the run is solved
        row = {
            "run": run.name,
            "run_id": run.run_id,
            "status": run.status,
            "label": judged.name,
            "reason": judged.reason,
            "site": site_of(run),
            "solver": manifest["facts"].get("solver"),
            "cells": manifest["facts"].get("cells"),
            "started": started,
            "duration_s": (ended - started).total_seconds(),
            "bytes": sum(entry["bytes"] for entry in manifest["content"].values()),
        }
        rows.append(row | _scores(run))
    columns = ["run", "run_id", "status", "label", "reason", "site", "solver", "cells"]
    out = pd.DataFrame(rows)
    return out if rows else pd.DataFrame(columns=[*columns, "started", "duration_s", "bytes"])


def _scores(run: Run) -> dict[str, float]:
    """The scores of a run, `nse discharge catchment` for its columns."""
    if "metrics" not in run.tables():
        return {}
    rows = run.table("metrics")
    parts = [rows[c].astype(str) for c in ("metric", "variable", "station_id", "window_name")]
    names = parts[0].str.cat(parts[1:], sep=" ")
    return dict(zip(names, rows["value"].astype(float), strict=True))


# -- ask --------------------------------------------------------------------------------------


def query(root: Path | str, sql: str) -> pd.DataFrame:
    """A SELECT over the completed runs of a project: one view per table of `TABLES`, whose rows
    carry their `run_id`, and the view `runs`. A table no run holds is there, and empty."""
    import duckdb

    runs = find(root, status="completed")
    with duckdb.connect(":memory:") as db:
        db.register("runs", table(runs))
        for name in TABLES:
            db.register(f"no_{name}", arrow_schema(name).empty_table())
            parts, files = [f"SELECT * FROM no_{name}"], []
            for k, run in enumerate(r for r in runs if _holds(r, name)):
                if run.format == run.changes.format:
                    files.append(str(run.path / "tables" / f"{name}.parquet").replace("'", "''"))
                else:  # an older run is converted by its reader
                    db.register(f"old_{name}_{k}", run.table(name))
                    parts.append(f"SELECT * FROM old_{name}_{k}")
            if files:
                listed = ", ".join(f"'{f}'" for f in files)
                parts.append(f"SELECT * FROM read_parquet([{listed}], union_by_name = true)")
            db.execute(f"CREATE VIEW {name} AS {' UNION ALL BY NAME '.join(parts)}")
        try:
            return db.execute(sql).df()
        except duckdb.Error as error:
            said = " ".join(str(error).split())
            raise UsageError(f"the query failed, {said}", code="E001") from error


def _holds(run: Run, name: str) -> bool:
    on_disk = run.changes.stored("table", name, run.format).name
    return (run.path / "tables" / f"{on_disk}.parquet").is_file()


# -- compare ----------------------------------------------------------------------------------


def compare(runs: list[Run], values_of: Callable[[Run], Mapping] | None = None) -> pd.DataFrame:
    """What differs between runs, one row per option, version, input, score or budget term and one
    column per run. What is the same everywhere is not shown. `values_of` gives the values the
    options of a run were read as: an option written two ways with one value is not shown."""
    if len(runs) < 2:
        raise UsageError(f"a comparison takes two runs or more, got {len(runs)}", code="E001")
    seen = {run.name: _facts_of(run) for run in runs}
    if len(seen) < len(runs):  # the same name in two projects
        seen = {str(run.path): _facts_of(run) for run in runs}
    out = pd.DataFrame(seen, dtype=object)
    same = out.apply(lambda row: len({repr(v) for v in row}) == 1, axis=1)
    if values_of is not None:
        values = [values_of(run) for run in runs]
        read = [what == "option" and _one_value(values, name) for what, name in out.index]
        same |= np.array(read, dtype=bool)
    out = out[~same]
    out.index = pd.MultiIndex.from_tuples(out.index, names=["what", "name"])
    return out.sort_index()


def _facts_of(run: Run) -> dict[tuple[str, str], Any]:
    made = run.provenance()
    facts = {("option", k): v for k, v in _flat(run.config()) if k != "run.name"}
    facts["version", "hydromodpy"] = made["hydromodpy"]["version"]
    facts["version", "sources"] = made["hydromodpy"]["sources"][:12]
    facts |= {("version", k): v for k, v in made["packages"].items()}
    facts |= {("input", Path(r["path"]).name): r["sha256"][:12] for r in made["inputs"]}
    facts |= {("score", k): v for k, v in _scores(run).items()}
    if "budgets" in run.tables():
        rows = run.table("budgets")
        net = (rows["flux_in"] - rows["flux_out"]).groupby([rows["zone_id"], rows["term"]]).mean()
        facts |= {("budget, m3/s", f"{zone} {term}"): v for (zone, term), v in net.items()}
    return facts


def _one_value(values: list[Mapping], name: str) -> bool:
    """Whether the option `name`, a dotted path, has one value in every run."""
    found = set()
    for node in values:
        for key in name.split("."):
            if not isinstance(node, Mapping) or key not in node:
                return False
            node = node[key]
        found.add(repr(node))
    return len(found) == 1


def _flat(tables: Mapping[str, Any], path: str = "") -> list[tuple[str, Any]]:
    """The keys of a project file under their dotted names."""
    out = []
    for key, value in tables.items():
        name = f"{path}{key}"
        out += _flat(value, f"{name}.") if isinstance(value, Mapping) else [(name, value)]
    return out


def difference(a: Run, b: Run, field: str):
    """`field` of a minus the one of b, at the dates they share."""
    one, two = a.grid(), b.grid()
    same = np.array_equal(one.cells, two.cells) and np.allclose(one.vertices, two.vertices)
    if not same:
        raise MeshError(
            f"{a.name} and {b.name} have different meshes: export {field} of both as rasters, "
            "then subtract",
            code="E302",
        )
    left, right = a.field(field), b.field(field)
    out = left - right
    if "time" in out.dims and out.sizes["time"] == 0:
        raise NotFoundError(f"{a.name} and {b.name} share no date of {field}", code="E002")
    return out.rename(field).assign_attrs(units=left.attrs.get("units"))


# -- make room --------------------------------------------------------------------------------


def purge(run: Run, names: Iterable[str]) -> int:
    """Delete fields of a completed run, by name or pattern (`budget_*`), or `solver` for the files
    of the solver. Give the bytes freed. Only what changes in time goes: the mesh, the properties,
    the tables and the last state stay, so the run still reads, starts another one and replays."""
    content = refuse_unfinished(run).manifest()["content"]
    done = run.purged()
    chosen: set[str] = set()
    for name in names:
        hits = {k for k in content if _purgeable(k) and _matches(k, name)}
        if not hits:
            fields = sorted(
                k.split("/", 1)[1] for k in content if _purgeable(k) and "solver/" not in k
            )
            raise NotFoundError(
                f"nothing named {name!r} to purge in {run.name}, it has {', '.join(fields)}",
                code="E002",
            )
        chosen |= hits
    going = sorted(chosen - set(done))
    # written first: a purge cut short leaves a run that says what may be missing
    document = {"names": sorted({*done, *going}), "at": now()}
    write_document(run.path / "purged.json", document, "hydromodpy.purged", str(FORMAT))
    for name in going:
        delete(run.path / name)
    return sum(content[name]["bytes"] for name in going)


def _purgeable(unit: str) -> bool:
    """Whether an entry of the manifest is a field over time, or a file of the solver."""
    top, _, rest = unit.partition("/")
    if top == "solver":
        return True
    stem = rest if rest in FIELDS else next((f for f in FIELDS if rest.startswith(f"{f}_")), None)
    return top == "fields.zarr" and stem is not None and FIELDS[stem].shape.startswith("time")


def _matches(unit: str, name: str) -> bool:
    top, _, rest = unit.partition("/")
    return top == "solver" if name == "solver" else top != "solver" and fnmatch(rest, name)


def delete(path: Path) -> None:
    """Delete a file or a folder that may already be gone."""
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


@dataclass(frozen=True)
class Trashed:
    """A run in the trash."""

    path: Path
    name: str
    at: datetime


def trash(run: Run, *, force: bool = False) -> Path:
    """Move a run to the trash of its project, and give its new folder."""
    if run.status == "running":
        raise StoreError(
            f"{run.name} is running, stop it first: `hmp stop {run.path}`", code="E800"
        )
    children = started_from(run)
    if children and not force:
        raise StoreError(
            f"{', '.join(c.name for c in children)} started from {run.name} and could not be "
            "replayed without it: trash them first, or force it",
            code="E800",
        )
    target = run.path.parent.parent / TRASH / f"{run.name}@{datetime.now(UTC).strftime(STAMP)}"
    target.parent.mkdir(exist_ok=True)
    return run.path.rename(target)


def started_from(run: Run) -> list[Run]:
    """The other runs of the project that start from the last state of this one."""
    children = []
    for path in sorted(run.path.parent.glob("*/provenance.json")):
        if run.run_id in [parent["run_id"] for parent in provenance_of(path.parent)["parents"]]:
            children.append(Run(path.parent))
    return children


def trashed(root: Path | str) -> pd.DataFrame:
    """The runs in the trash, the last one first."""
    rows = [(t.name, t.at, str(t.path)) for t in _in_trash(root)]
    return pd.DataFrame(rows, columns=["run", "trashed", "folder"])


def _in_trash(root: Path | str) -> list[Trashed]:
    found = []
    for path in (Path(root) / TRASH).glob("*@*"):
        name, _, stamp = path.name.rpartition("@")
        found.append(Trashed(path, name, datetime.strptime(stamp, STAMP).replace(tzinfo=UTC)))
    return sorted(found, key=lambda t: t.at, reverse=True)


def restore(root: Path | str, name: str) -> Path:
    """Take back the last trashed run of this name."""
    found = [t for t in _in_trash(root) if name in (t.name, t.path.name)]
    if not found:
        raise NotFoundError(f"no run {name!r} in {Path(root) / TRASH}", code="E002")
    target = Path(root) / "runs" / found[0].name
    if target.exists():
        raise StoreError(f"{target} exists, move it before the run comes back", code="E800")
    target.parent.mkdir(exist_ok=True)
    return found[0].path.rename(target)


def empty_trash(root: Path | str, older_than_days: float = 0.0) -> list[str]:
    """Delete for good the runs that were trashed at least so many days ago. Give their names."""
    limit = datetime.now(UTC) - timedelta(days=older_than_days)
    gone = [t for t in _in_trash(root) if t.at <= limit]
    for entry in gone:
        delete(entry.path)
    return [entry.name for entry in gone]


def collect(
    root: Path | str,
    *,
    solver_files_days: float = 30,
    trash_days: float = 30,
    dry_run: bool = False,
) -> pd.DataFrame:
    """Free what no one reads any more, one row per thing that goes, with its bytes.

    The solver files of the completed runs that are old enough, the old trash, the former attempts of a
    run that ended well, and the work folders that a killed process left behind.
    """
    root, today = Path(root), datetime.now(UTC)
    rows: list[tuple[str, Path, int]] = []
    runs = find(root)
    for run in (r for r in runs if sealed(r.path)):
        old = today - datetime.fromisoformat(run.manifest()["sealed_at"])
        if (run.path / "solver").is_dir() and old >= timedelta(days=solver_files_days):
            rows.append(("solver files", run.path / "solver", _bytes(run.path / "solver")))
        if (run.path / "attempts").is_dir():
            rows.append(("former attempts", run.path / "attempts", _bytes(run.path / "attempts")))
    for entry in _in_trash(root):
        if today - entry.at >= timedelta(days=trash_days):
            rows.append(("trash", entry.path, _bytes(entry.path)))
    if not any(r.status == "running" for r in runs):
        # a run of another project may share the folder for a moment, so a day passes first
        for work in (root / ".hmp" / "work").glob("*"):
            if today.timestamp() - work.stat().st_mtime > 86400:
                rows.append(("work folder", work, _bytes(work)))
    if not dry_run:
        for what, path, _ in rows:
            if what == "solver files":
                purge(open(path.parent), ["solver"])
            delete(path)
    return pd.DataFrame([(w, str(p), b) for w, p, b in rows], columns=["what", "path", "bytes"])


def cited(root: Path | str) -> set[str]:
    """The digests of every file a run of the project was made from."""
    made = [run for run in find(root) if (run.path / "provenance.json").is_file()]
    return {row["sha256"] for run in made for row in run.provenance()["inputs"]}


def _bytes(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())
