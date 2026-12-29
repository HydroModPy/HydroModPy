"""Read an archive: runs, their parameters and their data, in one folder that stands alone.

    card = read_archive("cheze.zip")         # what the archive holds, without unfolding it
    verify("cheze.zip")                      # [] when nothing is missing and nothing changed

An archive is a project folder, zipped or not. Unfolded, it opens and plays like any project:

    archive.json             what is here, one row per run, calibration and input
    files.sha256             the digest of each file, `sha256sum -c files.sha256` checks them
    dictionary.json          the unit and the meaning of each field, column and option
    ro-crate-metadata.json   the same content for the tools that read an RO-Crate
    README.md, CITATION.cff
    project.toml, ...        the files of the project, at their own place
    inputs/                  the files that sit outside the project folder
    runs/<name>/             the sealed runs, with the runs they start from
    sessions/<name>/         the calibrations, with every trial

A base is a folder of unfolded archives, `base/<archive>/` or `base/<theme>/<archive>/`. It has no index
of its own: `archive.json` is flat enough for DuckDB, pandas or a language model to read all of them, and
`runs.catalog` asks the tables of every run. A run keeps its `run_id` and a file its SHA-256 wherever they
go, so a base can tell that two archives hold the same one.

`VERSION` numbers this layout, apart from the format of a run (`store.FORMAT`). A key added to
`archive.json` does not change it, a reader ignores the keys it does not know. A key that goes away or
changes meaning raises it, and this module then converts the older ones: an archive is never written again.
`pipeline/publish.py` writes the archives.
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import shutil
import tarfile
import tempfile
import tomllib
import zipfile
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

import numpy as np

from hydromodpy.errors import StoreError
from hydromodpy.io import read_document, sha256_file
from hydromodpy.runs.folder import manifest_of, seal_problems, sealed
from hydromodpy.runs.identity import provenance_of
from hydromodpy.runs.label import label
from hydromodpy.runs.privacy import WINDOWS_PATH
from hydromodpy.runs.run import Run

SCHEMA = "hydromodpy.archive"
VERSION = 1
"""The layout of an archive, see the head of this file."""

CARD, DICTIONARY, CRATE = "archive.json", "dictionary.json", "ro-crate-metadata.json"
FILES = "files.sha256"
INPUTS, RUNS, SESSIONS = "inputs", "runs", "sessions"
PICKLES = frozenset({".pkl", ".pickle", ".joblib"})
"""Files that may run code when they are opened. An archive holds none."""

WGS84 = "EPSG:4326"
SAME = ("run_id", "status", "solution_key", "parents", "parameters", "scores")
"""What a row says of a run and `verify` reads again in the run."""

SHAREABLE = re.compile(
    r"(?i)cc0-1\.0|cc-by(-nc)?(-sa|-nd)?-\d\.\d(-[a-z]{2,3})?|etalab-\d\.\d|odbl-1\.0|odc-by-1\.0"
    r"|pddl-1\.0|ogl-uk-\d\.0|dl-de-(by|zero)-2\.0|nlod-\d\.0|mit(-0)?|isc|unlicense|apache-2\.0"
    r"|bsd-\d-clause|mpl-2\.0|epl-2\.0|eupl-1\.\d|cecill-\S+|[al]?gpl-\d\.\d(-only|-or-later)?\+?"
)
"""The licences, by their SPDX name, that let anyone give a file on."""


# -- read -------------------------------------------------------------------------------------


def read_archive(path: Path | str) -> dict:
    """The content of `archive.json`, from a folder or straight from a zip or a tar.

    Parameters
    ----------
    path : Path | str
        Archive, a folder or a file.

    Returns
    -------
    dict
        What the archive holds.

    Raises
    ------
    StoreError
        When it is no archive, or a newer HydroModPy wrote it.
    """
    path = Path(path).expanduser()
    if path.is_dir():
        if not (path / CARD).is_file():
            raise StoreError(f"{path} holds no {CARD}, it is no archive", code="E800")
        return _known(read_document(path / CARD, SCHEMA), path)
    with _opened(path) as (names, read):
        card = json.loads(read(_card_of(names, path)))
    if card.get("schema") != SCHEMA:
        raise StoreError(f"{path} has schema {card.get('schema')!r}, not {SCHEMA!r}", code="E824")
    return _known(card, path)


def _card_of(names: list[str], path: Path) -> str:
    """The name of the only `archive.json` a file holds at its top, or in one folder.

    Parameters
    ----------
    names : list[str]
        Names of the files in the zip or the tar.
    path : Path
        Archive, for the sentence.

    Returns
    -------
    str
        Name of the card.

    Raises
    ------
    StoreError
        When there is none, or several: one could be read and another one checked.
    """
    cards = [n for n in names if PurePosixPath(n).name == CARD and len(PurePosixPath(n).parts) < 3]
    if len(cards) != 1:
        said = "holds several" if cards else "holds no"
        raise StoreError(f"{path} {said} {CARD}, it is no archive", code="E800")
    return cards[0]


def _known(card: dict, path: Path) -> dict:
    """The card, or a refusal when its layout is one of a newer version.

    Parameters
    ----------
    card : dict
        Content of `archive.json`. Set in `runs.archive.read_archive`.
    path : Path
        Archive, for the sentence.

    Returns
    -------
    dict
        The same card.
    """
    if int(card["version"]) > VERSION:
        raise StoreError(
            f"{path} is an archive of version {card['version']} and this HydroModPy reads up to "
            f"{VERSION}: upgrade HydroModPy to read it",
            code="E824",
        )
    return card


@contextmanager
def _opened(path: Path) -> Iterator[tuple[list[str], object]]:
    """The names a zip or a tar holds, and the function that reads one of them.

    Parameters
    ----------
    path : Path
        Archive file. Set in `runs.archive.read_archive`.

    Yields
    ------
    tuple[list[str], Callable]
        Names of the files, and a function from a name to its bytes.
    """
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as file:
            yield file.namelist(), file.read
    elif path.is_file() and tarfile.is_tarfile(path):
        with tarfile.open(path) as file:
            yield file.getnames(), lambda name: file.extractfile(name).read()
    else:
        raise StoreError(f"{path} is no folder, no zip and no tar, it is no archive", code="E800")


@contextmanager
def unfolded(path: Path | str) -> Iterator[Path]:
    """The folder of an archive. A zip or a tar is unfolded for the time of the block, beside itself
    or in the temporary folder when nothing can be written there.

    An archive comes from someone else, so a name that would write outside the folder, or a link, is
    refused before a byte is written.

    Parameters
    ----------
    path : Path | str
        Archive, a folder or a file.

    Yields
    ------
    Path
        Folder that holds `archive.json`.

    Raises
    ------
    StoreError
        When the file is no archive or names a place outside of it.
    """
    path = Path(path).expanduser()
    if path.is_dir():
        yield path
        return
    with _opened(path) as (names, _):
        if away := [n for n in names if _goes_out(n)]:
            raise StoreError(f"{path} would write outside its folder: {away[0]}", code="E800")
        card = _card_of(names, path)
    beside = path.resolve().parent
    beside = beside if os.access(beside, os.W_OK) else Path(tempfile.gettempdir())
    _refuse_what_cannot_unfold(path, beside)
    with tempfile.TemporaryDirectory(dir=beside, prefix=".archive-") as folder:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as file:
                file.extractall(folder)
        else:
            with tarfile.open(path) as file:
                try:
                    file.extractall(folder, filter="data")
                except tarfile.FilterError as error:
                    raise StoreError(f"{path} is refused: {error}", code="E800") from error
        yield (Path(folder) / card).parent


def _refuse_what_cannot_unfold(path: Path, where: Path) -> None:
    """Refuse a file that holds a link, or more than the disk can take.

    Parameters
    ----------
    path : Path
        Zip or tar.
    where : Path
        Folder it is about to be unfolded in.

    Raises
    ------
    StoreError
        When it must not be unfolded.
    """
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as file:
            size = sum(one.file_size for one in file.infolist())
    else:
        with tarfile.open(path) as file:
            members = file.getmembers()
        size = sum(one.size for one in members)
        if links := [one.name for one in members if not (one.isfile() or one.isdir())]:
            raise StoreError(f"{path} is refused: {links[0]} is a link, no file", code="E800")
    if size > shutil.disk_usage(where).free:
        raise StoreError(
            f"{path} unfolds to {size / 1e9:.1f} GB, more than {where} has left", code="E800"
        )


def _goes_out(name: str) -> bool:
    """Tell whether a name leaves the folder it is read from.

    Parameters
    ----------
    name : str
        Relative path with `/`.

    Returns
    -------
    bool
        True for an absolute path or one with `..`.
    """
    path = PurePosixPath(name.replace("\\", "/"))
    return path.is_absolute() or ".." in path.parts or bool(WINDOWS_PATH.match(name))


def archives_in(base: Path) -> list[Path]:
    """The unfolded archives of a base, one or two folders down.

    Parameters
    ----------
    base : Path
        Folder of archives.

    Returns
    -------
    list[Path]
        Folders of the archives, sorted.
    """
    return sorted(p.parent for at in (f"*/{CARD}", f"*/*/{CARD}") for p in Path(base).glob(at))


# -- check ------------------------------------------------------------------------------------


def verify(path: Path | str) -> list[str]:
    """The problems of an archive, empty when it is whole and as it was made.

    It opens no script and no pickle. A zip or a tar is unfolded beside itself, then removed.

    Parameters
    ----------
    path : Path | str
        Archive, a folder or a file.

    Returns
    -------
    list[str]
        One sentence per problem.
    """
    with unfolded(path) as root:
        try:
            card = read_archive(root)
            return [
                *_file_problems(root, card),
                *_run_problems(root, card),
                *_claim_problems(card),
            ]
        except StoreError as error:
            return [str(error)]
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            return [
                f"{CARD} does not have the layout of an archive ({type(error).__name__}: {error})"
            ]


def _file_problems(root: Path, card: dict) -> list[str]:
    """What the files say against the list of the archive.

    Parameters
    ----------
    root : Path
        Folder of the archive.
    card : dict
        What the archive says it holds, from `runs.archive.read_archive`.

    Returns
    -------
    list[str]
        One sentence per file that is missing, changed, added or out of the folder.
    """
    out = []
    text = (root / FILES).read_text(encoding="utf-8") if (root / FILES).is_file() else ""
    files = [line.split("  ", 1) for line in text.splitlines()]
    listed = {CARD, CRATE, FILES, *(name for _, name in files)}
    for row in card["runs"]:
        if not _goes_out(row["path"]) and sealed(root / row["path"]):
            listed |= {f"{row['path']}/{n}" for n in manifest_of(root / row["path"])["content"]}
    for file in sorted(root.rglob("*")):
        name = PurePosixPath(file.relative_to(root).as_posix())
        if file.is_symlink():
            out.append(f"{name} is a link, remove it")
        elif file.is_dir():
            continue
        elif file.suffix.lower() in PICKLES:
            out.append(f"{name} may run code when it is opened, remove it")
        elif listed.isdisjoint([str(name), *map(str, name.parents)]):
            out.append(f"{name} was added since the archive was made")
    for digest, name in files:
        if _goes_out(name):
            out.append(f"{name} is a place outside the archive")
        elif not (root / name).is_file():
            out.append(f"{name} is missing")
        elif sha256_file(root / name) != digest:
            out.append(f"{name} changed since the archive was made")
    for name, digest in ((FILES, card["id"]), (CRATE, card["crate"])):
        if not (root / name).is_file():
            out.append(f"{name} is missing")
        elif sha256_file(root / name) != digest:
            out.append(f"{name} is not the one {CARD} was written with")
    return out


def _claim_problems(card: dict) -> list[str]:
    """What the archive says of itself against what its rows hold.

    Parameters
    ----------
    card : dict
        What the archive says it holds, from `runs.archive.read_archive`.

    Returns
    -------
    list[str]
        One sentence per reason it is not open, or not whole, when it says it is.
    """
    closed = closed_because(card["study"], card["inputs"]) if card["open"] else []
    lacks = lacking(card["runs"], card["inputs"]) if card["whole"] else []
    return [
        *(f"{CARD} says the archive is open, but {why}" for why in closed),
        *(f"{CARD} says the archive is whole, but {why}" for why in lacks),
    ]


def lacking(runs: Iterable[Mapping], inputs: Iterable[Mapping]) -> list[str]:
    """What an archive lacks to compute its runs again, by its rows.

    Parameters
    ----------
    runs : Iterable[Mapping]
        Rows of the runs.
    inputs : Iterable[Mapping]
        Rows of the inputs.

    Returns
    -------
    list[str]
        One sentence per lack.
    """
    out = [f"{row['path']} is left out" for row in inputs if not row["here"]]
    for row in runs:
        if row["status"] != "completed":
            out.append(f"{row['name']} is {row['status']}, so there is nothing to compute again")
        elif row["replayable"] is False:
            out.append(f"{row['name']} cannot be replayed")
    return out


def closed_because(study: Mapping, inputs: Iterable[Mapping]) -> list[str]:
    """Why an archive cannot be given to anyone, empty when it can.

    Parameters
    ----------
    study : Mapping
        Description of the study.
    inputs : Iterable[Mapping]
        Rows of the inputs.

    Returns
    -------
    list[str]
        One sentence per reason.
    """
    out = []
    if not is_open(study.get("license")):
        out.append("[study] license names no licence that lets anyone share the results")
    if not study.get("creators"):
        out.append("[study] creators names no author")
    return out + [
        f"{row['path']} has no licence that lets anyone share it"
        for row in inputs
        if row["here"] and not is_open(row["license"])
    ]


def is_open(license: str | None) -> bool:
    """Tell whether a licence lets anyone give the file on.

    Parameters
    ----------
    license : str | None
        SPDX name of the licence of a file, or several joined by `AND`.

    Returns
    -------
    bool
        False without a licence, and for one that is not in `SHAREABLE`.
    """
    parts = [part.strip(" ()") for part in (license or "").split(" AND ")]
    return all(SHAREABLE.fullmatch(part) for part in parts)


def written_provenance(folder: Path) -> dict:
    """The provenance of a run, empty when the run failed before it wrote one.

    Parameters
    ----------
    folder : Path
        Folder of the run.

    Returns
    -------
    dict
        Content of `provenance.json`.
    """
    return provenance_of(folder) if (folder / "provenance.json").is_file() else {}


def _run_problems(root: Path, card: dict) -> list[str]:
    """What the runs say against their seal, their inputs and the runs they start from.

    Parameters
    ----------
    root : Path
        Folder of the archive.
    card : dict
        What the archive says it holds, from `runs.archive.read_archive`.

    Returns
    -------
    list[str]
        One sentence per problem.
    """
    out = []
    seals = {
        row["run_id"]: root / row["path"] / "manifest.json"
        for row in card["runs"]
        if not _goes_out(row["path"])
    }
    known = {row["path"]: row["here"] for row in card["inputs"]}
    for row in card["runs"]:
        folder, name = root / row["path"], row["name"]
        if _goes_out(row["path"]) or not folder.is_dir():
            out.append(f"{name}: its folder {row['path']} is missing")
            continue
        try:
            out += [f"{name}: {said}" for said in _problems_of(folder, row, seals, known, root)]
        except (KeyError, OSError, TypeError, ValueError, StoreError) as error:
            out.append(f"{name}: cannot be read ({type(error).__name__}: {error})")
    return out


def _problems_of(
    folder: Path, row: dict, seals: dict[str, Path], known: dict[str, bool], root: Path
) -> list[str]:
    """What one run says against its seal, its row, its inputs and its parents.

    Parameters
    ----------
    folder : Path
        Folder of the run.
    row : dict
        What the archive says of it.
    seals : dict[str, Path]
        Manifest of each run of the archive, by run_id.
    known : dict[str, bool]
        Whether each input of the archive is in it, by path.
    root : Path
        Folder of the archive.

    Returns
    -------
    list[str]
        One sentence per problem.
    """
    out = []
    if sealed(folder):
        out += seal_problems(folder)
    elif row["status"] == "completed":
        out.append("has no manifest, so nothing says it is intact")
    provenance = written_provenance(folder)
    for one in provenance.get("inputs", []):
        if one["path"] not in known:
            out.append(f"{CARD} does not list its input {one['path']}")
        elif known[one["path"]] and not (root / one["path"]).is_file():
            out.append(f"the input {one['path']} is missing")
    for parent in provenance.get("parents", []):
        seal = seals.get(parent["run_id"])
        if seal is not None and seal.is_file() and sha256_file(seal) != parent["seal"]:
            out.append(f"starts from {parent['run']}, which is another run here")
    if (config := folder / "config.toml").is_file():
        out += [
            f"config.toml names the absolute path {text!r}"
            for text in strings_of(tomllib.loads(config.read_text(encoding="utf-8")))
            if PurePosixPath(text).is_absolute() or WINDOWS_PATH.match(text)
        ]
    if not out:  # a damaged run is said to be so, its tables are not opened
        today = row_of(Run(folder))
        out += [
            f"{CARD} says another {key} than the run"
            for key in SAME
            if not _agree(row[key], today[key])
        ]
    return out


def _agree(said: object, today: object) -> bool:
    """Tell whether a value of a row is still the one of the run.

    A later version may add a column to a row, so only what the row says is compared.

    Parameters
    ----------
    said : object
        Value of the row.
    today : object
        The same value, read in the run.

    Returns
    -------
    bool
        True when nothing the row says has changed.
    """
    if isinstance(said, dict) and isinstance(today, dict):
        return all(key in today and _agree(value, today[key]) for key, value in said.items())
    if isinstance(said, list) and isinstance(today, list):
        return len(said) == len(today) and all(map(_agree, said, today))
    return said == today


def strings_of(value: object) -> Iterator[str]:
    """Walk a value and yield every string it holds.

    Parameters
    ----------
    value : object
        String, mapping, list, tuple or other value.

    Yields
    ------
    str
        Each string, at any depth.
    """
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for part in value.values():
            yield from strings_of(part)
    elif isinstance(value, list | tuple):
        for part in value:
            yield from strings_of(part)


# -- what a run is, in one row ----------------------------------------------------------------


def row_of(run: Run) -> dict:
    """What a run is, in the words and the units of a table: where, when, with what, how good.

    Everything comes from the folder of the run. What an older run did not write is None or empty.

    Parameters
    ----------
    run : Run
        Run to describe, completed or not.

    Returns
    -------
    dict
        Row of `runs` in `archive.json`.
    """
    outcome, provenance, judged = run.outcome(), written_provenance(run.path), label(run)
    facts = run.manifest()["facts"] if sealed(run.path) else {}
    config = run.config()
    tables = run.tables()
    made = facts.get("calibration") or {}
    return {
        "run_id": run.run_id,
        "name": run.name,
        "path": f"{RUNS}/{run.name}",
        "status": run.status,
        "label": judged.name,
        "reason": judged.reason,
        "notes": run.notes(),
        "solution_key": outcome.get("solution_key"),
        "hydromodpy": provenance.get("hydromodpy", {}).get("version"),
        "started_at": outcome.get("started_at"),
        "ended_at": outcome.get("ended_at"),
        "error": outcome.get("error"),
        "solver": facts.get("solver"),
        "cells": facts.get("cells"),
        "site": config.get("site", {}).get("name"),
        **_place_of(run),
        **_period_of(run),
        "parents": [row["run_id"] for row in provenance.get("parents", [])],
        "session": made.get("session"),
        "options_recorded": "options" in provenance,
        "replayable": provenance.get("replayable", {}).get("ok"),
        "purged": run.purged(),
        "tables": tables,
        "parameters": _rows(
            run, "parameters", ("param_name", "zone_id", "value", "unit", "origin", "calibrated")
        ),
        "scores": _rows(
            run,
            "metrics",
            ("metric", "variable", "station_id", "value", "window_name", "window_role")
            + ("window_start", "window_end", "n_samples"),
        ),
        "checks": _rows(run, "checks", ("name", "value", "unit")),
    }


def _rows(run: Run, table: str, columns: tuple[str, ...]) -> list[dict]:
    """The rows of a small table of a run, in the types of JSON.

    Parameters
    ----------
    run : Run
        Run to read.
    table : str
        Name of the table.
    columns : tuple[str, ...]
        Columns to keep.

    Returns
    -------
    list[dict]
        One dict per row, empty when the run has no such table.
    """
    if table not in run.tables():
        return []
    frame = run.table(table)
    frame = frame[[c for c in columns if c in frame]]
    return json.loads(frame.to_json(orient="records", date_format="iso", double_precision=15))


def _place_of(run: Run) -> dict:
    """Where the catchment of a run is: its box in degrees, and its area.

    Parameters
    ----------
    run : Run
        Run to read.

    Returns
    -------
    dict
        `bbox` as [west, south, east, north] in WGS84 and `area_m2`. None on a synthetic site, which
        is nowhere, and without a catchment.
    """
    nowhere = {"bbox": None, "area_m2": None}
    if "catchment" not in run.tables():
        return nowhere
    layer = run.table("catchment")
    area = float(layer.geometry.area.sum())
    if "synthetic" in run.config().get("site", {}) or layer.crs is None:
        return nowhere | {"area_m2": area}
    box = layer.to_crs(WGS84).total_bounds
    return {"bbox": [round(float(v), 6) for v in box], "area_m2": area}


def _period_of(run: Run) -> dict:
    """The simulated days of a run, and how many steps they make.

    Parameters
    ----------
    run : Run
        Run to read.

    Returns
    -------
    dict
        `start`, `end` as ISO days and `steps`. None for a run without dates or without fields.
    """
    if not (run.path / "fields.zarr").is_dir():
        return {"start": None, "end": None, "steps": None}
    data = run.dataset()
    if "time_bounds" not in data:
        return {"start": None, "end": None, "steps": None}
    bounds = np.asarray(data["time_bounds"].values)
    if not int(data.attrs.get("dated", 1)):
        return {"start": None, "end": None, "steps": len(bounds)}
    days = bounds.astype("datetime64[D]")
    return {"start": str(days[0, 0]), "end": str(days[-1, 1]), "steps": len(bounds)}


# -- the type of a file -----------------------------------------------------------------------


def media_type(name: str) -> str:
    """Give the media type of a file from its suffix.

    Parameters
    ----------
    name : str
        File name or path. Set in `pipeline.publish._write_crate`.

    Returns
    -------
    str
        Media type, `application/octet-stream` when unknown.
    """
    suffix = PurePosixPath(name).suffix.lower()
    return MEDIA_TYPES.get(suffix) or mimetypes.guess_type(name)[0] or "application/octet-stream"


MEDIA_TYPES = dict(
    p.split(":")
    for p in (
        ".cff:application/yaml .csv:text/csv .gpkg:application/geopackage+sqlite3 "
        ".html:text/html .json:application/json .jsonl:application/jsonl .log:text/plain "
        ".md:text/markdown .parquet:application/vnd.apache.parquet .py:text/x-python "
        ".tar:application/x-tar .tif:image/tiff .tiff:image/tiff .toml:application/toml "
        ".tsv:text/tab-separated-values .txt:text/plain .yaml:application/yaml "
        ".yml:application/yaml .zip:application/zip"
    ).split()
)
