"""A run asked by a server: a JSON document in, a dict out, everything under one folder.

    job(document, folder, seconds=600)
    progress(folder)

The document has the keys of a project file. It comes from someone else, so it is checked
before it is loaded: plain JSON of a bounded size, one run, no other project file, and no text
that leads out of `folder`. The run then plays under a `Call.bounded`: the hosts the server
names, the files of `folder`, and the seconds it gives.

The form of the document is `hydromodpy.config.schema.json_schema()`.
"""

from __future__ import annotations

import json
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from hydromodpy.calibration.journal import open_session
from hydromodpy.call import Call
from hydromodpy.config.write import toml_text
from hydromodpy.errors import ConfigError, NotFoundError
from hydromodpy.io import atomic_write_text
from hydromodpy.runs.folder import outcome_of, status_of

MAX_CHARS = 1_000_000
"""Longest document, written as JSON. A project holds names and values, the data are files."""


def _texts(value: Any, key: str = "") -> Iterator[tuple[str, str]]:
    """Every text of a document, with its dotted key.

    Parameters
    ----------
    value : Any
        Document, or a part of it.
    key : str, optional
        Dotted key of `value`, empty at the root.

    Yields
    ------
    key : str
        Dotted key of the text.
    text : str
        The text itself.
    """
    if isinstance(value, str):
        yield key, value
    elif isinstance(value, dict):
        for name, inner in value.items():
            yield from _texts(inner, f"{key}.{name}" if key else str(name))
    elif isinstance(value, list):
        for i, inner in enumerate(value):
            yield from _texts(inner, f"{key}.{i}")


def refuse_hostile(document: dict, folder: Path) -> None:
    """Refuse a document that is not plain JSON, or that leads out of `folder`.

    Parameters
    ----------
    document : dict
        Document with the keys of a project file.
    folder : Path
        Resolved folder of the job. Set in `api.job.job`.

    Raises
    ------
    ConfigError
        When it is not plain JSON, too long, names a base or sites, or leaves the folder.
    """
    try:
        size = len(json.dumps(document, allow_nan=False))
        texts = list(_texts(document))
    except (TypeError, ValueError, RecursionError) as error:
        raise ConfigError(
            f"the document is no plain JSON ({error}), send finite numbers, texts, lists and tables",
            code="E101",
        ) from None
    if size > MAX_CHARS:
        raise ConfigError(
            f"the document takes {size} characters, more than {MAX_CHARS}, send the data as files",
            code="E101",
        )
    if "base" in document:
        raise ConfigError("a document reads no base file, send it whole", code="E107")
    if "sites" in document:
        raise ConfigError("a job is one run, send one document per site", code="E107")
    for key, text in texts:
        # whatever the key means, a text that is no path stays under the folder once joined to it
        try:
            path = (folder / Path(text.removeprefix("data:")).expanduser()).resolve()
        except (RuntimeError, ValueError):  # "~nobody", a null character
            path = Path()
        if not path.is_relative_to(folder):
            raise ConfigError(
                f"{key} = {text!r} leads out of the folder of the job, name a file inside it",
                code="E107",
            )


def job(
    document: dict,
    folder: Path | str,
    *,
    hosts: tuple[str, ...] = (),
    seconds: float | None = None,
) -> dict[str, Any]:
    """Play a document in `folder` as its [run] mode says, and give what `hmp run` gives.

    `hosts` are the ones a data source may ask, none by default.

    Parameters
    ----------
    document : dict
        Document with the keys of a project file, as plain JSON.
    folder : Path | str
        Folder of the job, created when missing.
    hosts : tuple[str, ...], optional
        Hosts a data source may ask.
    seconds : float | None, optional
        Longest time the run may take, in s, None for no limit.

    Returns
    -------
    dict[str, Any]
        What `api.verbs.run` gives for the mode of the document: the description of a run, the
        summary of a calibration, the path of an overview, the rows of a table under `cases`, or
        the cycles of a spin-up under `cycles`. It is plain JSON, a missing number is None.
    """
    from hydromodpy.api.verbs import run

    root = Path(folder).expanduser().resolve()
    refuse_hostile(document, root)
    root.mkdir(parents=True, exist_ok=True)
    file = root / "project.toml"
    atomic_write_text(file, toml_text(document))
    done = run(str(file), call=Call.bounded(root, hosts=tuple(hosts), seconds=seconds))
    if isinstance(done, dict):
        return done
    mode = _mode_of(root)
    rows = json.loads(done.to_json(orient="records", date_format="iso"))
    return {"mode": mode, "cycles" if mode == "spinup" else "cases": rows}


def _mode_of(folder: Path) -> str:
    """The mode the project file of a job asks for.

    Parameters
    ----------
    folder : Path
        Folder of the job.

    Returns
    -------
    str
        [run] mode, `simulation` when the file is not there or does not write it.
    """
    try:
        written = tomllib.loads((folder / "project.toml").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "simulation"
    return written.get("run", {}).get("mode", "simulation")


def progress(folder: Path | str) -> dict[str, Any]:
    """Where a job is, from what the mode of its last document writes.

    It is the last run, the calibration or the overview. The heartbeat of a run says whether it is
    alive.

    Parameters
    ----------
    folder : Path | str
        Folder of the job.

    Returns
    -------
    dict[str, Any]
        Outcome of the last started run, with its folder `run` and its `status`, or the document of
        the calibration, with its folder `session` and its `status`, or the folder `overview`.

    Raises
    ------
    NotFoundError
        When the job wrote nothing yet.
    """
    mode = _mode_of(Path(folder))
    if mode == "calibration":
        sessions = [open_session(p.parent) for p in Path(folder).glob("sessions/*/session.json")]
        if not sessions:
            raise NotFoundError(f"no calibration in {folder} yet", code="E002")
        session = max(sessions, key=lambda one: one.document["started_at"])
        return dict(session.document) | {"session": str(session.path), "status": session.status}
    if mode == "overview":
        pages = list(Path(folder).glob("overview/*/index.html"))
        if not pages:
            raise NotFoundError(f"no overview in {folder} yet", code="E002")
        page = max(pages, key=lambda one: one.stat().st_mtime)
        return {"overview": str(page.parent), "status": "completed"}
    runs = [p.parent for p in Path(folder).glob("runs/*/outcome.json")]
    if not runs:
        raise NotFoundError(f"no run in {folder} yet", code="E002")
    last = max(runs, key=lambda run: outcome_of(run)["started_at"])
    return outcome_of(last) | {"run": str(last), "status": status_of(last)}
