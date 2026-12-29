"""Write an archive: runs with their parameters and their data, for someone else or for a shared base.

    publish("project.toml", "cheze.zip")                 # the project, all its runs and calibrations
    publish("runs/nancon", "nancon.zip")                 # one run, and the runs it starts from
    publish(["project.toml", "runs/nancon"], "one.zip")  # the project with this run only

What is in an archive, and how it reads, is in `runs/archive.py`. This module goes through it in order:

1. gather   the project files, the runs, the runs they start from, the calibrations
2. place    a file of the project keeps its place, so its TOML and the copy of a run stay as they are;
            a file from elsewhere goes under `inputs/`, and the TOML that names it is rewritten
3. copy     an input goes in when its licence allows it, or when all of them are asked
4. clean    no host, user, path of the machine, e-mail or secret leaves
5. describe `archive.json` and the other documents, in `pipeline/describe.py`

A run that had to be rewritten gets a new seal, and its row keeps the digest of the first one
(`sealed_as`). An archive is `open` when anyone may redistribute it, and `whole` when every run in it can
be computed again from the archive alone. When it is not, the archive says why.
"""

from __future__ import annotations

import getpass
import os
import re
import shutil
import tarfile
import tomllib
import zipfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from typing import Any

from hydromodpy.calibration.journal import SCHEMA as SESSION
from hydromodpy.calibration.journal import lines_of, status_of
from hydromodpy.config.load import files_of, load
from hydromodpy.config.schema import ProjectBase
from hydromodpy.data.lock import UNDETERMINED_LICENSE, USER_FILE_SOURCE
from hydromodpy.errors import NotFoundError, StoreError, UsageError
from hydromodpy.io import (
    atomic_write_text,
    read_document,
    sha256_file,
    write_document,
)
from hydromodpy.pipeline.describe import describe
from hydromodpy.platform import host_name
from hydromodpy.runs.archive import (
    CARD,
    INPUTS,
    PICKLES,
    RUNS,
    SESSIONS,
    is_open,
    row_of,
    strings_of,
    written_provenance,
)
from hydromodpy.runs.catalog import find, purge
from hydromodpy.runs.folder import MANIFEST, digests, manifest_of, sealed
from hydromodpy.runs.identity import PROVENANCE, files_named, input_rows
from hydromodpy.runs.privacy import (
    EMAIL,
    HOME,
    POSIX_PATH,
    WINDOWS_PATH,
    clean,
    names_a_secret,
    redacted,
    text_files,
    without_secrets,
)
from hydromodpy.runs.run import Run
from hydromodpy.runs.run import open as open_run
from hydromodpy.runs.zarr_store import Study
from hydromodpy.store import FORMAT

CAMPAIGNS = "campaigns"
SCRIPTS = frozenset({".py", ".ipynb", ".sh", ".bash", ".bat", ".ps1", ".r", ".jl", ".m"})
NOT_COPIED = shutil.ignore_patterns(".hmp", "__pycache__", *(f"*{end}" for end in PICKLES))
"""What a copy leaves behind: the working files, and what runs code when it is opened."""

SESSION_TEXTS = frozenset({"session.json", "trials.jsonl", "report.md", "logs"})
"""The files of a calibration that may name the machine."""

QUOTED = re.compile(r'"([^"\\\n]+)"|' + r"'([^'\n]+)'")
"""A text of a TOML file, between its quotes."""


def publish(
    what: Run | Path | str | Iterable[Run | Path | str],
    target: Path | str,
    *,
    archive: str | None = None,
    inputs: bool = True,
    all_inputs: bool = False,
    fields: bool = True,
    study: Study | Mapping | None = None,
    force: bool = False,
) -> Path:
    """Write runs, calibrations or a whole project as a folder or an archive that stands alone.

    Parameters
    ----------
    what : Run | Path | str | Iterable[Run | Path | str]
        A project file, a run, a calibration session, or several of them, of one project. A project
        file with nothing beside it brings all its runs and calibrations.
    target : Path | str
        Folder to write, or file when it ends with `.zip` or `.tar`.
    archive : str | None, optional
        "tar" or "zip", None to read it from the end of `target`.
    inputs : bool, optional
        Whether to take the input files their licence allows.
    all_inputs : bool, optional
        Whether to take every input file, for a copy that stays private. An archive that holds a file
        nobody may redistribute says it is not open.
    fields : bool, optional
        False leaves out the fields that change in time. The mesh, the properties, the tables and the
        last state stay, and `hmp replay` gives the fields back.
    study : Study | Mapping | None, optional
        Description of the study, None to take `[study]` of the project, else of the first run.
    force : bool, optional
        Whether to take the runs that never completed. A running one is always refused.

    Returns
    -------
    Path
        Path of the folder or of the file written.

    Raises
    ------
    StoreError
        When a run cannot be published, the target already exists, or the copy still names the
        machine.
    UsageError
        When there is nothing to publish, or `archive` is unknown.
    """
    path = Path(target).expanduser()
    if archive not in (None, "tar", "zip"):
        raise UsageError(f"archive={archive!r} is not 'tar' or 'zip'", code="E001")
    if archive is None and path.suffix in (".tar", ".zip"):
        archive = path.suffix[1:]
    if archive is not None and path.suffix != f".{archive}":
        path = path.with_suffix(f".{archive}")
    if path.is_dir() and any(path.iterdir()):
        raise StoreError(
            f"{path} already holds files, give an empty folder or another name", code="E804"
        )
    if path.is_file():
        raise StoreError(f"{path} already exists, give another name", code="E804")

    asked = _gathered([what] if isinstance(what, Run | Path | str) else list(what), study, force)
    for name in (RUNS, SESSIONS):
        if path.resolve().is_relative_to(asked.root / name):
            raise UsageError(
                f"{path} is in {name}/ of the project, write the archive somewhere else",
                code="E001",
            )
    folder = path if archive is None else path.parent / f".{path.stem}.staging.{os.getpid()}"
    was_there = folder.is_dir()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        data = _build(folder, asked, inputs=inputs, all_inputs=all_inputs, fields=fields)
        if leaks := _leaks(folder, asked.study, data):
            shown = "; ".join(leaks[:5]) + (" ..." if len(leaks) > 5 else "")
            raise StoreError(
                f"the copy still names the machine: {shown}. Take it out of the file it comes from",
                code="E800",
            )
        if archive is not None:
            _pack(folder, path, archive)
    except BaseException:
        # the folder was absent or empty before, and a refused copy may hold a secret
        shutil.rmtree(folder, ignore_errors=True)
        if was_there:
            folder.mkdir()
        raise
    if archive is not None:
        shutil.rmtree(folder)
    return path


def _pack(folder: Path, path: Path, archive: str) -> None:
    """Put a folder in one file, `archive.json` first so a reader finds it at once.

    Parameters
    ----------
    folder : Path
        Folder of the archive.
    path : Path
        File to write.
    archive : str
        "tar" or "zip".
    """
    files = sorted((p for p in folder.rglob("*") if p.is_file()), key=lambda p: (p.name != CARD, p))
    part = path.with_name(f".{path.name}.part")
    try:
        if archive == "tar":
            with tarfile.open(part, "w") as tar:
                for file in files:
                    tar.add(
                        file, f"{path.stem}/{file.relative_to(folder).as_posix()}", filter=_bare
                    )
        else:
            with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as zipped:
                for file in files:
                    zipped.write(file, f"{path.stem}/{file.relative_to(folder).as_posix()}")
        part.replace(path)
    finally:
        part.unlink(missing_ok=True)


def _bare(member: tarfile.TarInfo) -> tarfile.TarInfo:
    """The header of a tar without the name of the user and of the group.

    Parameters
    ----------
    member : tarfile.TarInfo
        Header of a file.

    Returns
    -------
    tarfile.TarInfo
        The same header, owned by nobody.
    """
    member.uid = member.gid = 0
    member.uname = member.gname = ""
    return member


# -- 1. what goes in --------------------------------------------------------------------------


@dataclass
class _Asked:
    """What goes in the archive.

    Parameters
    ----------
    root : Path
        Folder of the project, where every relative path is read from.
    study : Study
        Description of the study.
    project : ProjectBase | None
        Project asked with its file, None when only runs or calibrations are.
    texts : list[Path]
        TOML files of the project, with their bases.
    runs : list[Run]
        Runs, each one after the runs it starts from.
    sessions : list[Path]
        Folders of the calibrations.
    attached : list[Path]
        Other files that `[study] attached` names, and the tables of the campaigns.
    missing : list[str]
        What the archive cannot hold, in words.
    moved : dict[Path, Path]
        Place where a run read a file outside the project -> where the same file is today.
    links : list[tuple[Path, Path]]
        Links of the project folder, each with the place it leads to.
    """

    root: Path
    study: Study
    project: ProjectBase | None
    texts: list[Path]
    runs: list[Run]
    sessions: list[Path]
    attached: list[Path]
    missing: list[str] = field(default_factory=list)
    moved: dict[Path, Path] = field(default_factory=dict)
    links: list[tuple[Path, Path]] = field(default_factory=list)


def _gathered(items: list, study: Study | Mapping | None, force: bool) -> _Asked:
    """Sort what was asked, and add the runs that the asked ones start from.

    Parameters
    ----------
    items : list
        Runs, sessions and project file asked. Set in `pipeline.publish.publish`.
    study : Study | Mapping | None
        Description given by the caller, None to read it from the project.
    force : bool
        Whether a run that never completed is taken.

    Returns
    -------
    _Asked
        What goes in the archive.
    """
    file, runs, sessions = None, [], []
    for item in items:
        if isinstance(item, Run):
            runs.append(item)
        elif (path := Path(item).expanduser()).suffix == ".toml":
            if file is not None:
                raise UsageError(
                    f"two project files, {file} and {path}: an archive holds one project",
                    code="E001",
                )
            file = path.resolve()
        elif (path / "session.json").is_file():
            sessions.append(path)
        else:
            runs.append(open_run(path))
    if not (file or runs or sessions):
        raise UsageError("nothing to publish, name a project file, a run or a session", code="E001")

    roots = {p.resolve().parent.parent for p in [*(run.path for run in runs), *sessions]}
    roots |= {file.parent} if file else set()
    if len(roots) > 1:
        raise UsageError(
            f"{', '.join(sorted(str(r) for r in roots))} are several projects: write one archive "
            "for each, a base holds them side by side",
            code="E001",
        )
    (root,) = roots

    project = None if file is None else load(file)
    if project is not None and not runs and not sessions:
        runs = [run for run in find(root) if run.status != "running"]
        runs = runs if force else [run for run in runs if run.status == "completed"]
        sessions = [p.parent for p in sorted((root / SESSIONS).glob("*/session.json"))]
        sessions = [p for p in sessions if _session(p)["status"] != "running"]
    for path in sessions:
        if (document := _session(path))["status"] == "running":
            raise StoreError(
                f"the calibration {path.name} is still running, wait for it", code="E800"
            )
        kept = [root / RUNS / name for name in document.get("runs", {})]
        runs += [open_run(p) for p in kept if (p / "outcome.json").is_file()]
    for run in runs:
        _refuse_a_poor(run, force)

    asked = _Asked(root, _study_of(study, project, runs), project, [], [], sessions, [])
    asked.links = _links_of(root)
    if project is not None:
        asked.texts = files_of(file)
        asked.attached = _attached(asked)
    _with_parents(asked, runs)
    return asked


def _links_of(root: Path) -> list[tuple[Path, Path]]:
    """The links of a project folder, with where they lead. A licence names a file by either.

    Parameters
    ----------
    root : Path
        Folder of the project.

    Returns
    -------
    list[tuple[Path, Path]]
        Link and its end, the runs and the calibrations left aside.
    """
    out = []
    for folder, below, files in os.walk(root):
        if Path(folder) == root:
            below[:] = [name for name in below if name not in (RUNS, SESSIONS, ".hmp", ".git")]
        out += [Path(folder) / name for name in (*below, *files)]
    return [(p, p.resolve()) for p in out if p.is_symlink()]


def _session(path: Path) -> dict:
    """The document of a calibration, its status being the one of today.

    Parameters
    ----------
    path : Path
        Folder of the session.

    Returns
    -------
    dict
        Content of `session.json`.
    """
    document = read_document(path / "session.json", SESSION)
    return document | {"status": status_of(document)}


def _refuse_a_poor(run: Run, force: bool) -> None:
    """Refuse a run that is running, broken, or that never completed.

    Parameters
    ----------
    run : Run
        Run to check.
    force : bool
        Whether a run that never completed is taken.

    Raises
    ------
    StoreError
        When the run cannot be published.
    """
    if sealed(run.path):
        if problems := run.problems():
            raise StoreError(
                f"{run.name} has a broken seal: {'; '.join(problems)}. Run it again before publishing",
                code="E800",
            )
    elif run.status == "running":
        raise StoreError(f"{run.name} is still running, wait for it or stop it", code="E800")
    elif not force:
        raise StoreError(
            f"{run.name} is {run.status}, not completed: run it again, or publish what it holds "
            "with --force",
            code="E800",
        )


def _study_of(given: Study | Mapping | None, project: ProjectBase | None, runs: list[Run]) -> Study:
    """The study of the caller, else the one of the project, else of the first run that has one.

    Parameters
    ----------
    given : Study | Mapping | None
        Description given by the caller.
    project : ProjectBase | None
        Project asked, None without one.
    runs : list[Run]
        Runs asked.

    Returns
    -------
    Study
        Description of the study, empty when nobody wrote one.
    """
    if given is not None:
        return given if isinstance(given, Study) else Study.model_validate(dict(given))
    if project is not None:
        return project.study
    written = (run.config().get("study") for run in runs)
    return Study.model_validate(next((one for one in written if one), {}))


def _attached(asked: _Asked) -> list[Path]:
    """The files of `[study] attached`, the sites table and the tables of the campaigns.

    Parameters
    ----------
    asked : _Asked
        What goes in the archive, with its project.

    Returns
    -------
    list[Path]
        Files, each one once.

    Raises
    ------
    UsageError
        When a pattern names nothing, or a file out of the project folder.
    """
    found = []
    for pattern in asked.study.attached:
        hits = [] if Path(pattern).is_absolute() else sorted(asked.root.glob(pattern))
        hits = [p for p in hits if p.is_file() and p.resolve().is_relative_to(asked.root)]
        if not hits:
            raise UsageError(
                f"[study] attached names {pattern!r}, and no file of the project folder is so named",
                code="E001",
            )
        if unsafe := [p.name for p in hits if p.suffix.lower() in PICKLES]:
            raise UsageError(
                f"[study] attached names {unsafe[0]}, which may run code when it is opened: save it "
                "as Parquet, CSV or JSON",
                code="E001",
            )
        found += hits
    if asked.project.sites is not None:
        found += [p for p in files_named(asked.project.sites, asked.root) if _inside(p, asked.root)]
    found += sorted((asked.root / CAMPAIGNS).glob("*.parquet"))  # the .gpkg says the same
    return list(dict.fromkeys(p.resolve() for p in found))


def _inside(path: Path, root: Path) -> bool:
    """Tell whether a file is in the project folder, once its links are followed.

    Parameters
    ----------
    path : Path
        File.
    root : Path
        Folder of the project, resolved.

    Returns
    -------
    bool
        True when it is.
    """
    return path.resolve().is_relative_to(root)


def _with_parents(asked: _Asked, runs: list[Run]) -> None:
    """Fill the runs of the archive, each one after the runs it starts from.

    Parameters
    ----------
    asked : _Asked
        What goes in the archive, whose `runs` and `missing` are filled.
    runs : list[Run]
        Runs asked.
    """
    known = {run.run_id: run for run in find(asked.root)}
    done: dict[str, Run] = {}

    def add(run: Run) -> None:
        """Add the parents of a run, then the run.

        Parameters
        ----------
        run : Run
            Run to add.
        """
        if run.run_id in done:
            return
        for row in written_provenance(run.path).get("parents", []):
            if row["run_id"] in known:
                _refuse_a_poor(known[row["run_id"]], force=False)
                add(known[row["run_id"]])
            else:
                asked.missing.append(f"{run.name} starts from the run {row['run']}, which is gone")
        done[run.run_id] = run

    for run in runs:
        add(run)
    asked.runs = list(done.values())


# -- 2. where each file goes ------------------------------------------------------------------


@dataclass(frozen=True)
class _Places:
    """Where a file of the machine goes in the archive.

    Parameters
    ----------
    root : Path
        Folder of the project, whose files keep their place.
    outside : dict[Path, str]
        Folder that is not in the project -> its folder in the archive.
    """

    root: Path
    outside: dict[Path, str]

    def of(self, path: Path) -> str | None:
        """The place of a file or a folder in the archive, None when it has none.

        Parameters
        ----------
        path : Path
            Absolute path on the machine, its links followed.

        Returns
        -------
        str | None
            Path from the folder of the archive.
        """
        if path.is_relative_to(self.root):
            return path.relative_to(self.root).as_posix()
        for folder, name in self.outside.items():
            if path.is_relative_to(folder):
                return (PurePosixPath(name) / path.relative_to(folder).as_posix()).as_posix()
        return None

    def toml(self, text: str, folder: Path) -> str:
        """A TOML text with the paths that lead out of the project turned to the archive.

        Parameters
        ----------
        text : str
            Text of the file.
        folder : Path
            Folder its relative paths are read from, on the machine.

        Returns
        -------
        str
            The same text when it names nothing outside.
        """
        here = self.of(folder)

        def turned(match: re.Match) -> str:
            """The quoted text, or its new path.

            Parameters
            ----------
            match : re.Match
                Match of `QUOTED`.

            Returns
            -------
            str
                Text with its quotes.
            """
            said = match.group(1) or match.group(2)
            quote = match.group(0)[0]
            return f"{quote}{self.word(said, folder, here)}{quote}"

        return QUOTED.sub(turned, text)

    def word(self, said: str, folder: Path, here: str | None = ".") -> str:
        """One value: the new path when it leads out of the project, else the value as it is.

        Parameters
        ----------
        said : str
            Text of a key.
        folder : Path
            Folder a relative path is read from, on the machine.
        here : str | None, optional
            The same folder in the archive.

        Returns
        -------
        str
            Text of the key in the archive.
        """
        there = _on_disk(said, folder)
        if there is None or here is None:
            return said
        written_here = not Path(said).expanduser().is_absolute()
        if written_here and folder.is_relative_to(self.root) and there.is_relative_to(self.root):
            return said
        place = self.of(there)
        if place is None:
            return said
        new = os.path.relpath(place, here)
        # a word that is no path, such as an address, comes back as it was
        return said if new == os.path.normpath(said) else PurePosixPath(*Path(new).parts).as_posix()


def _on_disk(said: str, folder: Path) -> Path | None:
    """The place a text names on the machine, None when it cannot be a path.

    Parameters
    ----------
    said : str
        Text of a key.
    folder : Path
        Folder a relative path is read from.

    Returns
    -------
    Path | None
        Absolute path, its links followed, whether something is there or not.
    """
    try:
        return (folder / Path(said).expanduser()).resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _places(asked: _Asked, files: Iterable[Path]) -> _Places:
    """Give a folder of the archive to each folder outside the project that holds a file.

    A folder the project names (`folder = "../shared"`) goes whole under one name, so what is read
    from it keeps its layout. Else the folder of the file does.

    Parameters
    ----------
    asked : _Asked
        What goes in the archive.
    files : Iterable[Path]
        Input files and project files, their links followed.

    Returns
    -------
    _Places
        Where each file goes.
    """
    away = sorted({f for f in files if not f.is_relative_to(asked.root)})
    named = set()
    for text, folder in _tomls(asked):
        for said in strings_of(tomllib.loads(text)):
            there = _on_disk(said, folder)
            if there is not None and there.is_dir() and not there.is_relative_to(asked.root):
                named.add(there)
    folders = {
        next((n for n in sorted(named) if f.is_relative_to(n)), f.parent)  # the widest one first
        for f in away
    }
    folders = [
        f for f in sorted(folders) if not any(f != g and f.is_relative_to(g) for g in folders)
    ]
    out: dict[Path, str] = {}
    for folder in folders:
        mine = folder == Path.home() or folder.name in ("", getpass.getuser())
        stem = f"{INPUTS}/{'data' if mine else folder.name}"
        name, k = stem, 2
        while name in out.values() or (asked.root / name).exists():
            name, k = f"{stem}_{k}", k + 1
        out[folder] = name
    return _Places(asked.root, out)


def _tomls(asked: _Asked) -> Iterable[tuple[str, Path]]:
    """Every TOML text of the archive, with the folder its paths are read from.

    Parameters
    ----------
    asked : _Asked
        What goes in the archive.

    Yields
    ------
    tuple[str, Path]
        Text of the file, and folder on the machine.
    """
    for file in asked.texts:
        yield file.read_text(encoding="utf-8"), file.parent
    for run in asked.runs:
        if (config := run.path / "config.toml").is_file():
            yield config.read_text(encoding="utf-8"), asked.root
    for path in asked.sessions:
        for file in sorted(path.rglob("*.toml")):
            yield file.read_text(encoding="utf-8"), asked.root


# -- 3. the copy ------------------------------------------------------------------------------


def _build(root: Path, asked: _Asked, *, inputs: bool, all_inputs: bool, fields: bool) -> set[str]:
    """Fill the folder of an archive.

    Parameters
    ----------
    root : Path
        Folder to fill, empty.
    asked : _Asked
        What goes in the archive.
    inputs : bool
        Whether to take the inputs their licence allows.
    all_inputs : bool
        Whether to take all of them.
    fields : bool
        Whether to keep the fields that change in time.

    Returns
    -------
    set[str]
        Places of the input files, which may name people: the author of a record signs it.
    """
    known = _inputs_of(asked)
    places = _places(asked, [*known, *asked.texts])
    held = [_input_row(asked, places, path, row) for path, row in known.items()]
    for path, row in zip(known, held, strict=True):
        if row["here"] and (all_inputs or (inputs and is_open(row["license"]))):
            _copy(path, root / row["path"])
            sidecar = path.with_name(f"{path.name}.json")  # what the data cache knows of the file
            if sidecar.is_file():
                text = without_secrets(sidecar.read_text(encoding="utf-8"))
                atomic_write_text(root / f"{row['path']}.json", text)
        else:
            row["here"] = False
    for file in asked.texts:
        text = places.toml(file.read_text(encoding="utf-8"), file.parent)
        place = root / places.of(file)
        place.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(place, text)
    asked.attached = [file for file in asked.attached if file not in known]
    for file in asked.attached:
        _copy(file, root / places.of(file))
        if file.is_relative_to(asked.root / CAMPAIGNS):
            _without_the_machine(root / places.of(file))

    rows, seals = [], {}
    for run in asked.runs:
        copy = _copy_run(root, asked, run, places, seals, fields=fields)
        first = run.path / "manifest.json"
        rows.append(
            row_of(open_run(copy))  # the copy, which says nothing of the machine any more
            | {
                "seal": sha256_file(copy / "manifest.json") if first.is_file() else None,
                "sealed_as": sha256_file(first) if first.is_file() else None,
            }
        )
    sessions = [_copy_session(root, path, places, rows) for path in asked.sessions]
    describe(
        root,
        asked.study,
        asked.runs,
        title=asked.runs[0].name if asked.runs else asked.root.name,
        project=[places.of(file) for file in (*asked.texts, *asked.attached)],
        missing=asked.missing,
        runs=rows,
        sessions=sessions,
        inputs=held,
    )
    here = [row["path"] for row in held if row["here"]]
    return {*here, *(f"{path}.json" for path in here)}


def _without_the_machine(table: Path) -> None:
    """Take the paths and the names of the machine out of the errors of a campaign table.

    Parameters
    ----------
    table : Path
        Parquet file, rewritten in place when it says one.
    """
    import pyarrow as pa
    import pyarrow.parquet as pq

    content = pq.read_table(table)
    if "error" not in content.column_names:
        return
    said = content["error"].to_pylist()
    cleaned = [redacted(one, table.parent) if isinstance(one, str) else one for one in said]
    if cleaned != said:
        at = content.column_names.index("error")
        column = pa.array(cleaned, content.schema.field(at).type)
        pq.write_table(content.set_column(at, content.schema.field(at), column), table)


def _copy(source: Path, target: Path) -> None:
    """Copy a file, its folders made.

    Parameters
    ----------
    source : Path
        File to read.
    target : Path
        File to write.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)


def _inputs_of(asked: _Asked) -> dict[Path, dict]:
    """Every file the runs read and the project names: its place on the machine -> its row.

    Parameters
    ----------
    asked : _Asked
        What goes in the archive.

    Returns
    -------
    dict[Path, dict]
        Rows with `bytes`, `sha256`, `source` and `license`. A file that changed between two runs
        has the row of the one that matches the disk, when there is one.
    """
    out: dict[Path, dict] = {}
    for run in asked.runs:
        _find_moved(asked, run)
        for row in written_provenance(run.path).get("inputs", []):
            path = (asked.root / row["path"]).resolve()
            path = asked.moved.get(path, path)
            if path in out and out[path]["sha256"] != row["sha256"]:
                asked.missing.append(f"{run.name} read another content of {path.name}")
                if path.is_file() and sha256_file(path) != row["sha256"]:
                    continue
            out[path] = dict(row)
    # an attached file whose licence keeps it private is an input like another
    private = [p for p in asked.attached if (said := _declared(asked, p)) and not is_open(said)]
    for path in private:
        if path not in out:
            (row,) = input_rows([path], asked.root)
            out[path] = row | {"source": USER_FILE_SOURCE, "license": None}
    if asked.project is not None:
        mine = {*asked.texts, *asked.attached}
        for path in files_named(asked.project, asked.root):
            path = path.resolve()
            if path not in out and path not in mine:
                (row,) = input_rows([path], asked.root)
                out[path] = row | {"source": USER_FILE_SOURCE, "license": None}
    return out


def _find_moved(asked: _Asked, run: Run) -> None:
    """Find the files a run read outside the project, when the project was moved or copied since.

    A provenance keeps such a file by its absolute path, and the project names it by a relative one, so
    a tree copied elsewhere is found again through the project. The content has to be the same. Without
    this, a copy beside its original would put each file in the archive twice.

    Parameters
    ----------
    asked : _Asked
        What goes in the archive, whose `moved` is filled.
    run : Run
        Run to read.
    """
    rows = written_provenance(run.path).get("inputs", [])
    read = {(asked.root / row["path"]).resolve(): row["sha256"] for row in rows}
    away = {
        p: sha
        for p, sha in read.items()
        if p not in asked.moved and not p.is_relative_to(asked.root)
    }
    if not away:
        return
    config = run.path / "config.toml"
    said = tomllib.loads(config.read_text(encoding="utf-8")) if config.is_file() else {}
    # every text counts: one that is no path names a place where nothing is
    named = [place for one in strings_of(said) if (place := _on_disk(one, asked.root))]
    for path, sha in away.items():
        # beside a file the project names, or what follows the name of a folder it names
        near = [place.parent / path.name for place in named]
        near += [
            place.joinpath(*path.parts[path.parts.index(place.name) + 1 :])
            for place in named
            if place.name in path.parts
        ]
        if path in near and path.is_file():
            continue  # it is where the project says
        found = next((p for p in near if p.is_file() and sha256_file(p) == sha), None)
        if found is not None:
            asked.moved[path] = found


def _input_row(asked: _Asked, places: _Places, path: Path, row: dict) -> dict:
    """The row of an input in the archive, with its licence and who gave it.

    Parameters
    ----------
    asked : _Asked
        What goes in the archive.
    places : _Places
        Where each file goes.
    path : Path
        File on the machine.
    row : dict
        Row of the file, from `pipeline.publish._inputs_of`.

    Returns
    -------
    dict
        Row of `inputs` in `archive.json`. `here` says whether the file can be copied.
    """
    license, by, source = row.get("license"), "source", row.get("source")
    from_a_service = bool(source) and not source.endswith(USER_FILE_SOURCE)
    if not license or license == UNDETERMINED_LICENSE:
        license, by = _declared(asked, path, by_name=from_a_service), "study"
    if from_a_service:
        get = f"the data source {source!r}"
    else:
        get = "the authors of the study"
    same = path.is_file() and sha256_file(path) == row["sha256"]
    if not same:
        asked.missing.append(
            f"{path.name} {'changed since the run' if path.is_file() else 'is gone from the machine'}"
        )
    return {
        "path": places.of(path),
        "name": path.name,
        "sha256": row["sha256"],
        "bytes": row["bytes"],
        "source": source,
        "license": license,
        "licensed_by": by if license else None,
        "here": same,
        "get": get,
    }


def _declared(asked: _Asked, path: Path, *, by_name: bool = False) -> str | None:
    """The licence `[study] input_licenses` gives to a file, None when it gives none.

    Parameters
    ----------
    asked : _Asked
        What goes in the archive, with its study.
    path : Path
        File on the machine.
    by_name : bool, optional
        True leaves `"*"` out, for a file someone else serves: its terms are not the user's to give.

    Returns
    -------
    str | None
        Licence of the last pattern that names the file, by its place or through a link.
    """
    names = [path, *(link / path.relative_to(to) for link, to in asked.links if _under(path, to))]
    found = None
    for pattern, license in asked.study.input_licenses.items():
        if pattern == "*":
            found = found if by_name else license
            continue
        whole = Path(os.path.normpath(asked.root / pattern))
        # the folder before the first joker, its links followed
        plain = next((p for p in whole.parents if not re.search(r"[*?\[]", str(p))), whole.parent)
        real = plain.resolve() / whole.relative_to(plain)
        if any(fnmatch(str(name), str(one)) for name in names for one in (whole, real)):
            found = license
    return found


def _under(path: Path, folder: Path) -> bool:
    """Tell whether a file is a place or below it.

    Parameters
    ----------
    path : Path
        File, its links followed.
    folder : Path
        File or folder, its links followed.

    Returns
    -------
    bool
        True when it is.
    """
    return path.is_relative_to(folder)


def _copy_run(
    root: Path, asked: _Asked, run: Run, places: _Places, seals: dict[str, str], *, fields: bool
) -> Path:
    """Copy a run. It stays as it was sealed, unless a path had to change.

    Parameters
    ----------
    root : Path
        Folder of the archive.
    asked : _Asked
        What goes in the archive.
    run : Run
        Run to copy.
    places : _Places
        Where each file goes.
    seals : dict[str, str]
        Digest of the manifest of the runs copied before, by run_id, updated in place.
    fields : bool
        Whether to keep the fields that change in time.

    Returns
    -------
    Path
        Folder of the copy.
    """
    copy = root / RUNS / run.name
    shutil.copytree(run.path, copy, ignore=NOT_COPIED)
    clean(copy)

    config = copy / "config.toml"
    text = config.read_text(encoding="utf-8") if config.is_file() else ""
    turned = places.toml(text, places.root)
    before = written_provenance(run.path)
    if not before:  # it failed before it read anything
        if turned != text:
            config.write_text(turned, encoding="utf-8")
        return copy
    before = {k: v for k, v in before.items() if k not in ("schema", "version")}
    after = _turned(before, places)
    after["inputs"] = [
        row | {"path": places.of(asked.moved.get(read, read))}
        for row in before.get("inputs", [])
        for read in [(places.root / row["path"]).resolve()]
    ]
    after["parents"] = [
        row | {"seal": seals.get(row["run_id"], row["seal"])} for row in before.get("parents", [])
    ]
    if turned != text or after != before:
        config.write_text(turned, encoding="utf-8")
        write_document(copy / "provenance.json", after, PROVENANCE, str(FORMAT))
        if sealed(run.path):
            manifest = manifest_of(run.path) | {"content": digests(copy)}
            manifest = {k: v for k, v in manifest.items() if k not in ("schema", "version")}
            write_document(copy / "manifest.json", manifest, MANIFEST, str(FORMAT))
    if sealed(copy):
        seals[run.run_id] = sha256_file(copy / "manifest.json")
        if not fields:
            try:
                purge(open_run(copy), ["*"])
            except NotFoundError:  # a run that solved nothing has no such field
                pass
    return copy


def _turned(value: Any, places: _Places) -> Any:
    """A value of a document with its paths out of the project turned to the archive.

    Parameters
    ----------
    value : Any
        Value read from JSON.
    places : _Places
        Where each file goes.

    Returns
    -------
    Any
        The same value with other texts.
    """
    if isinstance(value, dict):
        return {k: _turned(v, places) for k, v in value.items()}
    if isinstance(value, list):
        return [_turned(v, places) for v in value]
    return places.word(value, places.root) if isinstance(value, str) else value


def _copy_session(root: Path, path: Path, places: _Places, runs: list[dict]) -> dict:
    """Copy a calibration with every trial, and say in one row what it looked for and found.

    Parameters
    ----------
    root : Path
        Folder of the archive.
    path : Path
        Folder of the session.
    places : _Places
        Where each file goes.
    runs : list[dict]
        Rows of the runs of the archive.

    Returns
    -------
    dict
        Row of `sessions` in `archive.json`.
    """
    copy = root / SESSIONS / path.name
    shutil.copytree(path, copy, ignore=NOT_COPIED)
    clean(copy, names=SESSION_TEXTS)
    for file in sorted(copy.rglob("*.toml")):
        file.write_text(
            places.toml(file.read_text(encoding="utf-8"), places.root), encoding="utf-8"
        )
    document = _session(path)
    kept = {row["name"]: row["run_id"] for row in runs}
    best = document.get("best") or {}
    return {
        "session_id": document.get("session_id"),
        "name": path.name,
        "path": f"{SESSIONS}/{path.name}",
        "status": document["status"],
        "started_at": document.get("started_at"),
        "ended_at": document.get("ended_at"),
        "trials": sum(line["trial"] is not None for line in lines_of(path)),
        "cost": best.get("cost"),
        "phases": [
            {k: one.get(k) for k in ("name", "method", "status", "trials")}
            | {"parameters": [{"name": n} | p for n, p in (one.get("parameters") or {}).items()]}
            for one in document.get("phases", [])
        ],
        "found": [
            {"site": site, "parameter": name, "key": document["keys"][name], "value": value}
            for site, case in (best.get("cases") or {}).items()
            for name, value in case["values"].items()
        ],
        "runs": [kept[name] for name in document.get("runs", {}) if name in kept],
    }


# -- 4. nothing of the machine ----------------------------------------------------------------


def _leaks(root: Path, study: Study, data: set[str]) -> list[str]:
    """List what a copy still says of the machine.

    Parameters
    ----------
    root : Path
        Folder of the archive.
    study : Study
        Study, whose contact is there on purpose.
    data : set[str]
        Places of the input files, where an e-mail is part of the record.

    Returns
    -------
    list[str]
        One sentence per leak, empty when there is none.
    """
    root = Path(root).resolve()
    host, user = host_name(), getpass.getuser()
    homes = (f"/home/{user}/", f"/Users/{user}/")
    found = []
    texts = {*text_files(root)}
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = path.relative_to(root).as_posix()
        if path in texts:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        elif rel.startswith((f"{RUNS}/", f"{SESSIONS}/")):
            continue  # the stores HydroModPy writes, whose names are all in the documents
        else:
            lines = _texts_in(path)
        # a script divides and builds paths, and a binary file holds chance ones: only the ones under
        # a home or a disk are looked for there
        script = path.suffix.lower() in SCRIPTS or path not in texts
        for number, line in enumerate(lines, 1):
            where = f"{rel}:{number}"
            if host and len(host) >= 4 and host in line:
                found.append(f"{where} names the host {host}")
            if user and any(home in line for home in homes):
                found.append(f"{where} names the user {user}")
            if script and HOME.search(line):
                found.append(f"{where} names a path of the machine")
            if not script:
                found += [f"{where} names the outside path {p}" for p in POSIX_PATH.findall(line)]
                if WINDOWS_PATH.search(line):
                    found.append(f"{where} names a Windows path")
            if rel not in data:
                mails = [mail for mail in EMAIL.findall(line) if mail != study.contact]
                found += [f"{where} names the e-mail {mail}" for mail in mails]
            if names_a_secret(line):
                found.append(f"{where} names a secret")
    return found


def _texts_in(path: Path) -> list[str]:
    """The texts a binary file holds: the text columns of a Parquet file, else what can be read.

    Parameters
    ----------
    path : Path
        Table, database or raster.

    Returns
    -------
    list[str]
        One text per value or per run of eight printable characters.
    """
    if path.suffix.lower() == ".parquet":
        import pyarrow as pa
        import pyarrow.parquet as pq

        content = pq.read_table(path)
        texts = [
            f
            for f in content.schema
            if pa.types.is_string(f.type) or pa.types.is_large_string(f.type)
        ]
        return [v for f in texts for v in content[f.name].unique().to_pylist() if v]
    if path.suffix.lower() not in (".gpkg", ".sqlite", ".dbf", ".pdf", ".docx", ".xlsx"):
        return []
    return [one.decode("ascii") for one in re.findall(rb"[\x20-\x7e]{8,}", path.read_bytes())]
