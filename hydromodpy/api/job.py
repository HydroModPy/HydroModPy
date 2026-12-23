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
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from hydromodpy.call import Call
from hydromodpy.config.load import load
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
    """Play a document in `folder`, and say what the run is, like `hmp show`.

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
        Description of the run, as built by `api.verbs.described`.
    """
    from hydromodpy.api.verbs import described
    from hydromodpy.pipeline.run import run

    root = Path(folder).expanduser().resolve()
    refuse_hostile(document, root)
    root.mkdir(parents=True, exist_ok=True)
    file = root / "project.toml"
    atomic_write_text(file, toml_text(document))
    return described(run(load(file), Call.bounded(root, hosts=tuple(hosts), seconds=seconds)))


def progress(folder: Path | str) -> dict[str, Any]:
    """Where the last run of a job is: its outcome, whose heartbeat says it is alive.

    Parameters
    ----------
    folder : Path | str
        Folder of the job.

    Returns
    -------
    dict[str, Any]
        Outcome of the last started run, with its folder `run` and its `status`.

    Raises
    ------
    NotFoundError
        When the folder holds no run yet.
    """
    runs = [p.parent for p in Path(folder).glob("runs/*/outcome.json")]
    if not runs:
        raise NotFoundError(f"no run in {folder} yet", code="E002")
    last = max(runs, key=lambda run: outcome_of(run)["started_at"])
    return outcome_of(last) | {"run": str(last), "status": status_of(last)}
