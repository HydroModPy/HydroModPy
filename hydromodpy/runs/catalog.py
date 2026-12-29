"""Find the runs of one or several projects, ask their tables, compare them, write a note on one,
and make room on the disk.

    find("project", name="nancon", status="completed")
    query("project", "SELECT run_id, term, avg(flux_out) FROM budgets GROUP BY ALL")
    query(["nancon", "semnon"], "SELECT project, run, note FROM runs")
    note(open("runs/nancon"), "the one of the paper")

There is no index. The folders of `runs/` say all there is to say, so nothing gets out of date, and a
run copied by hand into the project is found. A run never opens a file another one writes, so nothing
here takes a lock.

Free disk without losing a run with `purge`: the fields go, the project, the tables, the mesh and the
last state stay, and `hmp replay` gives the fields back. `trash` moves a run to the folder `trash/` of
the project, where `ls` shows it, and `restore` takes it back.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from hydromodpy.errors import HmpError, MeshError, NotFoundError, StoreError, UsageError
from hydromodpy.events import warn
from hydromodpy.fields import FIELDS
from hydromodpy.io import atomic_write_text, file_lock, write_document
from hydromodpy.runs.archive import archives_in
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


def projects_of(root: Path | str | Iterable[Path | str]) -> list[Path]:
    """The folders of one or several projects, each one once.

    A base, which is a folder of archives (`runs/archive.py`), gives the folder of each archive.

    Parameters
    ----------
    root : Path | str | Iterable[Path | str]
        Project folder, base of archives, or several.

    Returns
    -------
    list[Path]
        Folders, in the order they were given.

    Raises
    ------
    NotFoundError
        When one of them is no folder.
    """
    given = [root] if isinstance(root, str | Path) else root
    folders = {}
    for path in (Path(one).expanduser() for one in given):
        if not path.is_dir():
            raise NotFoundError(f"no project folder at {path}", code="E002")
        held = [] if (path / "runs").is_dir() else archives_in(path)
        for one in held or [path]:
            folders.setdefault(one.resolve(), one)
    return list(folders.values())


def find(
    root: Path | str | Iterable[Path | str],
    *,
    name: str | None = None,
    status: str | None = None,
    site: str | None = None,
    key: str | None = None,
    label: str | None = None,
) -> list[Run]:
    """Give the runs of one or several projects, the newest first.

    `name` takes every version of a name, or a pattern (`nancon_*`). A folder that cannot be read is
    said in a warning and left out.

    Parameters
    ----------
    root : Path | str | Iterable[Path | str]
        Project folder, which holds `runs/`, or several.
    name : str | None, optional
        Name of the runs, with all its versions, or a pattern, None for every name.
    status : str | None, optional
        Status of the runs, None for every status.
    site : str | None, optional
        Name of the site, None for every site.
    key : str | None, optional
        Solution key, None for every key.
    label : str | None, optional
        Name of the trust label, None for every label.

    Returns
    -------
    list[Run]
        Runs that match.
    """
    found = []
    paths = [p for one in projects_of(root) for p in (one / "runs").glob("*/outcome.json")]
    for path in paths:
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
            warn(f"{folder} is left out: {error}")
    return [run for _, _, run in sorted(found, key=lambda row: row[:2], reverse=True)]


def site_of(run: Run) -> str | None:
    """The name of the site of a run.

    Parameters
    ----------
    run : Run
        Run to read. Set in `runs.catalog.find` or `runs.catalog.table`.

    Returns
    -------
    str | None
        Name of the site in the project of the run, None without one.
    """
    return run.config().get("site", {}).get("name")


def table(runs: Iterable[Run]) -> pd.DataFrame:
    """One row per run: what it is, how far to trust it, its note, what it weighs, its scores.

    `project` is the name of its folder, or the whole path when two projects have the same name.

    Parameters
    ----------
    runs : Iterable[Run]
        Runs to list. From `runs.catalog.find`.

    Returns
    -------
    pd.DataFrame
        One row per run, with its scores as columns.
    """
    rows, runs = [], list(runs)
    projects = {run.path.resolve().parent.parent for run in runs}
    alone = len({p.name for p in projects}) == len(projects)
    for run in runs:
        project = run.path.resolve().parent.parent
        outcome, done = run.outcome(), sealed(run.path)
        manifest = run.manifest() if done else {"facts": {}, "content": {}}
        judged, started = label_of(run), pd.Timestamp(outcome["started_at"])
        ended = pd.Timestamp(outcome["ended_at"])  # NaT while the run is solved
        row = {
            "project": project.name if alone else str(project),
            "run": run.name,
            "run_id": run.run_id,
            "status": run.status,
            "label": judged.name,
            "reason": judged.reason,
            "note": note_of(run),
            "site": site_of(run),
            "solver": manifest["facts"].get("solver"),
            "cells": manifest["facts"].get("cells"),
            "started": started,
            "duration_s": (ended - started).total_seconds(),
            "bytes": sum(entry["bytes"] for entry in manifest["content"].values()),
        }
        rows.append(row | _scores(run))
    columns = ["project", "run", "run_id", "status", "label", "reason", "note", "site", "solver"]
    columns += ["cells"]
    out = pd.DataFrame(rows)
    return out if rows else pd.DataFrame(columns=[*columns, "started", "duration_s", "bytes"])


def _scores(run: Run) -> dict[str, float]:
    """The scores of a run, `nse discharge catchment` for its columns.

    Parameters
    ----------
    run : Run
        Run to read. Set in `runs.catalog.compare` or `runs.catalog.table`.

    Returns
    -------
    dict[str, float]
        Value of each score by `metric variable station_id window_name`, empty without the table
        `metrics`.
    """
    if "metrics" not in run.tables():
        return {}
    rows = run.table("metrics")
    parts = [rows[c].astype(str) for c in ("metric", "variable", "station_id", "window_name")]
    names = parts[0].str.cat(parts[1:], sep=" ")
    return dict(zip(names, rows["value"].astype(float), strict=True))


# -- ask --------------------------------------------------------------------------------------


def query(root: Path | str | Iterable[Path | str], sql: str) -> pd.DataFrame:
    """Run a SELECT over the completed runs of one or several projects.

    There is one view per table of `TABLES`, whose rows carry their `run_id`, and the view `runs`,
    which has the `project` and the `note` of each run. A table no run holds is there, and empty. A
    run copied in two places is read once.

    Parameters
    ----------
    root : Path | str | Iterable[Path | str]
        Project folder, which holds `runs/`, or several.
    sql : str
        SELECT in the dialect of DuckDB.

    Returns
    -------
    pd.DataFrame
        Result of the query.

    Raises
    ------
    UsageError
        When the query fails.
    """
    import duckdb

    runs = list({run.run_id: run for run in find(root, status="completed")}.values())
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
    """Tell whether a run holds a table.

    Parameters
    ----------
    run : Run
        Run to read. Set in `runs.catalog.query`.
    name : str
        Name of the table as this version writes it. Set in `runs.catalog.query`.

    Returns
    -------
    bool
        True when the file of the table is there.
    """
    on_disk = run.changes.stored("table", name, run.format).name
    return (run.path / "tables" / f"{on_disk}.parquet").is_file()


# -- compare ----------------------------------------------------------------------------------


def compare(runs: list[Run], values_of: Callable[[Run], Mapping] | None = None) -> pd.DataFrame:
    """Give what differs between runs.

    There is one row per option, version, input, score or budget term and one column per run. What
    is the same everywhere is not shown. An option written two ways with one value, as `values_of`
    reads it, is not shown.

    Parameters
    ----------
    runs : list[Run]
        Runs to compare, two at least. Set in `api.verbs.compare`.
    values_of : Callable[[Run], Mapping] | None, optional
        Function that gives the values the options of a run were read as, None to compare the
        written ones.

    Returns
    -------
    pd.DataFrame
        Table indexed by (what, name).

    Raises
    ------
    UsageError
        When fewer than two runs are given.
    """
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
    """Gather the facts of a run that a comparison shows.

    Parameters
    ----------
    run : Run
        Run to read. Set in `runs.catalog.compare`.

    Returns
    -------
    dict[tuple[str, str], Any]
        Value of each option, version, input, score and mean net budget term (in m3/s) by (what,
        name).
    """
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
    """Whether the option `name`, a dotted path, has one value in every run.

    Parameters
    ----------
    values : list[Mapping]
        Values of the options of each run. Set in `runs.catalog.compare`.
    name : str
        Dotted path of the option. Set in `runs.catalog.compare`.

    Returns
    -------
    bool
        True when every run has the option with one value.
    """
    found = set()
    for node in values:
        for key in name.split("."):
            if not isinstance(node, Mapping) or key not in node:
                return False
            node = node[key]
        found.add(repr(node))
    return len(found) == 1


def _flat(tables: Mapping[str, Any], path: str = "") -> list[tuple[str, Any]]:
    """The keys of a project file under their dotted names.

    Parameters
    ----------
    tables : Mapping[str, Any]
        Tables of a project file. From `Run.config`.
    path : str, optional
        Dotted prefix of the keys, empty at the top.

    Returns
    -------
    list[tuple[str, Any]]
        (dotted name, value) pairs.
    """
    out = []
    for key, value in tables.items():
        name = f"{path}{key}"
        out += _flat(value, f"{name}.") if isinstance(value, Mapping) else [(name, value)]
    return out


def difference(a: Run, b: Run, field: str):
    """`field` of a minus the one of b, at the dates they share.

    Parameters
    ----------
    a : Run
        First run.
    b : Run
        Run subtracted from the first.
    field : str
        Name of the field.

    Returns
    -------
    xarray.DataArray
        `field` of `a` minus the one of `b` at the dates they share, with the units of `a`.

    Raises
    ------
    MeshError
        When the two runs have different meshes.
    NotFoundError
        When the two runs share no date.
    """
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


# -- write on a run ---------------------------------------------------------------------------


def note(run: Run, text: str, key: str = "note") -> dict[str, str]:
    """Write what you think of a run in its `notes.json`, which the seal does not hold.

    A note changes no result: the run stays the same one, and `hmp verify` still says it is whole.
    A text under a key replaces the former one, and an empty text removes it.

    Parameters
    ----------
    run : Run
        Run to write on, whatever its status. From `api.verbs.run_of` or `runs.run.open`.
    text : str
        What to remember of the run.
    key : str, optional
        Name of the note, to hold several.

    Returns
    -------
    dict[str, str]
        Notes of the run by key.
    """
    with file_lock(run.path.parent.parent / ".hmp" / "notes.lock"):
        notes = {k: v for k, v in run.notes().items() if k != key}
        if text.strip():
            notes[key] = text.strip()
        path = run.path / "notes.json"
        if notes:
            atomic_write_text(path, json.dumps(notes, indent=2, ensure_ascii=False) + "\n")
        else:
            path.unlink(missing_ok=True)
    return notes


def note_of(run: Run) -> str | None:
    """The notes of a run on one line, None without one.

    Parameters
    ----------
    run : Run
        Run to read.

    Returns
    -------
    str | None
        The note, then the ones that have a name of their own with this name before them.
    """
    said = [text if key == "note" else f"{key}: {text}" for key, text in run.notes().items()]
    return "; ".join(said) or None


# -- make room --------------------------------------------------------------------------------


def purge(run: Run, names: Iterable[str]) -> int:
    """Delete fields of a completed run and give the bytes freed.

    A name is a field or a pattern (`budget_*`), or `solver` for the files of the solver. Only what
    changes in time goes: the mesh, the properties, the tables and the last state stay, so the run
    still reads, starts another one and replays.

    Parameters
    ----------
    run : Run
        Completed run. From `api.verbs.run_of` or `runs.run.open`.
    names : Iterable[str]
        Names or patterns of what to delete.

    Returns
    -------
    int
        Bytes freed.

    Raises
    ------
    NotFoundError
        When a name matches nothing to purge.
    """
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
    """Whether an entry of the manifest is a field over time, or a file of the solver.

    Parameters
    ----------
    unit : str
        Entry of the manifest. Set in `runs.catalog.purge`.

    Returns
    -------
    bool
        True for a field over time or a file of the solver.
    """
    top, _, rest = unit.partition("/")
    if top == "solver":
        return True
    stem = rest if rest in FIELDS else next((f for f in FIELDS if rest.startswith(f"{f}_")), None)
    return top == "fields.zarr" and stem is not None and FIELDS[stem].shape.startswith("time")


def _matches(unit: str, name: str) -> bool:
    """Tell whether a name of `purge` selects an entry of the manifest.

    Parameters
    ----------
    unit : str
        Entry of the manifest. Set in `runs.catalog.purge`.
    name : str
        Name or pattern, or `solver`. Set in `runs.catalog.purge`.

    Returns
    -------
    bool
        True when the name selects the entry.
    """
    top, _, rest = unit.partition("/")
    return top == "solver" if name == "solver" else top != "solver" and fnmatch(rest, name)


def delete(path: Path) -> None:
    """Delete a file or a folder that may already be gone.

    Parameters
    ----------
    path : Path
        File or folder to delete.
    """
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


@dataclass(frozen=True)
class Trashed:
    """A run in the trash.

    Parameters
    ----------
    path : Path
        Folder of the run in the trash.
    name : str
        Name of the run.
    at : datetime
        Time it was trashed, in UTC.
    """

    path: Path
    name: str
    at: datetime


def trash(run: Run, *, force: bool = False) -> Path:
    """Move a run to the trash of its project, and give its new folder.

    Parameters
    ----------
    run : Run
        Run to move. From `api.verbs.run_of`.
    force : bool, optional
        True to trash a run that other runs start from.

    Returns
    -------
    Path
        New folder of the run.

    Raises
    ------
    StoreError
        When the run is running, or other runs start from it and `force` is False.
    """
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
    """The other runs of the project that start from the last state of this one.

    Parameters
    ----------
    run : Run
        Run whose last state others may start from. From `api.verbs.run_of`.

    Returns
    -------
    list[Run]
        Runs that start from it.
    """
    children = []
    for path in sorted(run.path.parent.glob("*/provenance.json")):
        if run.run_id in [parent["run_id"] for parent in provenance_of(path.parent)["parents"]]:
            children.append(Run(path.parent))
    return children


def trashed(root: Path | str) -> pd.DataFrame:
    """The runs in the trash, the last one first.

    Parameters
    ----------
    root : Path | str
        Project folder.

    Returns
    -------
    pd.DataFrame
        Table with the columns `run`, `trashed` and `folder`.
    """
    rows = [(t.name, t.at, str(t.path)) for t in _in_trash(root)]
    return pd.DataFrame(rows, columns=["run", "trashed", "folder"])


def _in_trash(root: Path | str) -> list[Trashed]:
    """List the runs in the trash, the last one first.

    Parameters
    ----------
    root : Path | str
        Project folder.

    Returns
    -------
    list[Trashed]
        Trashed runs.
    """
    found = []
    for path in (Path(root) / TRASH).glob("*@*"):
        name, _, stamp = path.name.rpartition("@")
        found.append(Trashed(path, name, datetime.strptime(stamp, STAMP).replace(tzinfo=UTC)))
    return sorted(found, key=lambda t: t.at, reverse=True)


def restore(root: Path | str, name: str) -> Path:
    """Take back the last trashed run of this name.

    Parameters
    ----------
    root : Path | str
        Project folder.
    name : str
        Name of the run, or of its folder in the trash.

    Returns
    -------
    Path
        Folder of the run under `runs/`.

    Raises
    ------
    NotFoundError
        When the trash holds no run of this name.
    StoreError
        When a run folder of this name exists.
    """
    found = [t for t in _in_trash(root) if name in (t.name, t.path.name)]
    if not found:
        raise NotFoundError(f"no run {name!r} in {Path(root) / TRASH}", code="E002")
    target = Path(root) / "runs" / found[0].name
    if target.exists():
        raise StoreError(f"{target} exists, move it before the run comes back", code="E800")
    target.parent.mkdir(exist_ok=True)
    return found[0].path.rename(target)


def empty_trash(root: Path | str, older_than_days: float = 0.0) -> list[str]:
    """Delete for good the runs that were trashed at least so many days ago. Give their names.

    Parameters
    ----------
    root : Path | str
        Project folder.
    older_than_days : float, optional
        Least time in the trash, in days.

    Returns
    -------
    list[str]
        Names of the deleted runs.
    """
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

    Parameters
    ----------
    root : Path | str
        Project folder.
    solver_files_days : float, optional
        Age in days from which the solver files of a completed run go.
    trash_days : float, optional
        Age in days from which a trashed run goes.
    dry_run : bool, optional
        True to list without deleting.

    Returns
    -------
    pd.DataFrame
        Table with the columns `what`, `path` and `bytes`.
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
    """The digests of every file a run of the project was made from.

    Parameters
    ----------
    root : Path | str
        Project folder.

    Returns
    -------
    set[str]
        SHA-256 of each input file.
    """
    made = [run for run in find(root) if (run.path / "provenance.json").is_file()]
    return {row["sha256"] for run in made for row in run.provenance()["inputs"]}


def _bytes(path: Path) -> int:
    """Sum the sizes of the files under a folder.

    Parameters
    ----------
    path : Path
        Folder to measure. Set in `runs.catalog.collect`.

    Returns
    -------
    int
        Size in bytes.
    """
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())
