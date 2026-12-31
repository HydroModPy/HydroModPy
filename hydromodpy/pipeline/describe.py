"""Say what an archive holds, for a person and for a program: the documents `pipeline/publish.py` ends with.

    describe(folder, study, runs, title = "nancon", project = ["project.toml"], ...)

They are written in this order, each one over what is there already:

    dictionary.json          the unit and the meaning of each field, column and option of the runs
    CITATION.cff, README.md  who made the study, what is here, what was left out and why
    files.sha256             the digest of each file, as `sha256sum -c` reads it
    ro-crate-metadata.json   the same content for the tools that read an RO-Crate
    archive.json             one row per run, calibration and input, read by `runs/archive.py`

What a run sealed is under its `manifest.json`, so `files.sha256` holds the digest of the manifest and not
the one of each array.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from hydromodpy.config.explain import facts_of
from hydromodpy.config.schema import project_class
from hydromodpy.fields import FIELDS, SERIES
from hydromodpy.io import atomic_write_text, canonical_json, sha256_file, write_document
from hydromodpy.options import field_at
from hydromodpy.runs.archive import (
    CARD,
    CRATE,
    DICTIONARY,
    FILES,
    RUNS,
    SCHEMA,
    VERSION,
    closed_because,
    lacking,
    media_type,
    written_provenance,
)
from hydromodpy.runs.folder import digests, manifest_of, sealed
from hydromodpy.runs.run import Run
from hydromodpy.runs.zarr_store import Study
from hydromodpy.store import TABLES, table_units

# %% constants
CITATION = "CITATION.cff"
RO_CRATE = "https://w3id.org/ro/crate/1.1"
SOFTWARE_URL = "https://github.com/HydroModPy/HydroModPy"
TERMS_URL = "https://docs.hydromodpy.fr/terms#"


# %% the archive
def describe(
    root: Path,
    study: Study,
    held: list[Run],
    *,
    title: str,
    project: list[str],
    missing: list[str],
    runs: list[dict],
    sessions: list[dict],
    inputs: list[dict],
) -> None:
    """Write the documents of an archive, `archive.json` once the others are there.

    Parameters
    ----------
    root : Path
        Folder of the archive, whose data are in place.
    study : Study
        Description of the study.
    held : list[Run]
        Runs of the archive, as they are on the machine.
    title : str
        Title for a study that has none.
    project : list[str]
        Places of the project files.
    missing : list[str]
        What the copy could not find.
    runs : list[dict]
        Rows of the runs.
    sessions : list[dict]
        Rows of the calibrations.
    inputs : list[dict]
        Rows of the inputs.
    """
    now = datetime.now(UTC).replace(microsecond=0).isoformat()
    closed = closed_because(study.model_dump(), inputs)
    missing = [*dict.fromkeys(missing), *lacking(runs, inputs)]
    said = {
        "made_at": now,
        "study": study.model_dump(mode="json", exclude={"input_licenses", "attached"}),
        "open": not closed,
        "closed_because": closed,
        "whole": not missing,
        "missing": missing,
        "project": project,
        "runs": runs,
        "sessions": sessions,
        "inputs": inputs,
    }
    atomic_write_text(
        root / DICTIONARY, json.dumps(_dictionary(held), indent=1, ensure_ascii=False) + "\n"
    )
    if study.creators:
        _write_citation(root, study)
    _write_readme(root, said)
    files = _files_of(root)
    atomic_write_text(root / FILES, "".join(f"{row['sha256']}  {row['path']}\n" for row in files))
    _write_crate(root, study, study.title or title, said, files)
    # the crate holds the date, so it has its own digest and leaves the id to the content
    marks = {"id": sha256_file(root / FILES), "crate": sha256_file(root / CRATE)}
    write_document(root / CARD, marks | said, SCHEMA, str(VERSION))


# %% what an archive holds
def _files_of(root: Path) -> list[dict]:
    """The files of an archive. What a run sealed is under its manifest, which stands for it.

    Parameters
    ----------
    root : Path
        Folder of the archive, before its last three documents.

    Returns
    -------
    list[dict]
        Rows with `path`, `bytes` and `sha256`, sorted.
    """
    under_seal = {
        f"{RUNS}/{copy.name}/{name}"
        for copy in (root / RUNS).glob("*/")
        if sealed(copy)
        for name in manifest_of(copy)["content"]
    }
    out = []
    for file in sorted(p for p in root.rglob("*") if p.is_file()):
        name = file.relative_to(root).as_posix()
        parts = PurePosixPath(name)
        if not under_seal.intersection([name, *(p.as_posix() for p in parts.parents)]):
            out.append({"path": name, "bytes": file.stat().st_size, "sha256": sha256_file(file)})
    return out


def _dictionary(runs: list[Run]) -> dict:
    """The unit and the meaning of what an archive holds, for a reader that has no HydroModPy.

    Parameters
    ----------
    runs : list[Run]
        Runs of the archive.

    Returns
    -------
    dict
        `fields`, `series`, `tables` and `options`, by name.
    """
    stored = {name for run in runs for name in _stored_fields(run)}
    tables = sorted({name for run in runs for name in run.tables()} & {*TABLES})
    keys: dict[str, Any] = {}
    for run in runs:
        for key, tables_there in _leaves(written_provenance(run.path).get("options", {})):
            keys.setdefault(key, tables_there)
    options = {}
    for key in sorted(keys):
        found = field_at(project_class(), tuple(key.split(".")), keys[key])
        if found is not None:
            facts = facts_of(key.rpartition(".")[2], found)
            options[key] = {"unit": facts["unit"], "meaning": facts["description"]}
    return {
        "fields": {
            name: {"unit": spec.units, "axes": spec.shape, "meaning": spec.long_name}
            for name, spec in FIELDS.items()
            if name in stored
        },
        "series": {
            name: {"unit": spec.units, "meaning": spec.long_name} for name, spec in SERIES.items()
        },
        "tables": {name: table_units(name) for name in tables},
        "options": options,
    }


def _stored_fields(run: Run) -> list[str]:
    """The names of the fields a run stores.

    Parameters
    ----------
    run : Run
        Run to read.

    Returns
    -------
    list[str]
        Names, empty for a run that has none.
    """
    store = run.path / "fields.zarr"
    return [p.name for p in store.iterdir() if p.is_dir()] if store.is_dir() else []


def _leaves(options: dict) -> Iterable[tuple[str, dict]]:
    """The dotted keys of the options of a run, with the tables they were read in.

    Parameters
    ----------
    options : dict
        Options of the provenance, by section.

    Yields
    ------
    tuple[str, dict]
        Dotted key, and `options` to pick the class of a table by.
    """
    stack = [("", options)]
    while stack:
        above, value = stack.pop()
        for name, inner in value.items():
            key = f"{above}.{name}" if above else name
            if isinstance(inner, dict) and inner:
                stack.append((key, inner))
            elif isinstance(inner, list) and inner and all(isinstance(v, dict) for v in inner):
                stack += [(key, v) for v in inner]
            else:
                yield key, options


# %% the documents
def _write_citation(root: Path, study: Study) -> None:
    """Write `CITATION.cff` from the study.

    Parameters
    ----------
    root : Path
        Folder of the archive.
    study : Study
        Study with its creators.
    """
    lines = [
        "cff-version: 1.2.0",
        f"title: {json.dumps(study.title or 'A HydroModPy study')}",
        "authors:",
    ]
    for name in study.creators:
        family, _, given = name.partition(",")
        lines.append(f"  - family-names: {json.dumps(family.strip() or name.strip())}")
        if given.strip():
            lines.append(f"    given-names: {json.dumps(given.strip())}")
    lines += [
        f"{k}: {json.dumps(v)}" for k, v in (("doi", study.doi), ("license", study.license)) if v
    ]
    atomic_write_text(root / CITATION, "\n".join(lines) + "\n")


def _write_readme(root: Path, said: dict) -> None:
    """Write the README of an archive, after the one of the project when it is attached.

    Parameters
    ----------
    root : Path
        Folder of the archive.
    said : dict
        Content of `archive.json`.
    """
    file = root / "README.md"
    own = file.read_text(encoding="utf-8").rstrip() + "\n\n" if file.is_file() else ""
    study = said["study"]
    title = (
        study["title"] or (said["runs"] or said["sessions"] or [{"name": "A project"}])[0]["name"]
    )
    parts = [f"{own}# {title}"]
    if study["objective"]:
        parts.append(study["objective"])
    parts.append(
        "This is an archive of HydroModPy. It stands alone: unfold it and it is a project folder, "
        f"whose runs read, compare and play again. `{CARD}` lists what it holds and `{DICTIONARY}` "
        "gives the unit and the meaning of each name."
    )
    if said["runs"]:
        listed = [
            f"- `{r['path']}`: label `{r['label']}`, {r['reason']} (status {r['status']})"
            for r in said["runs"]
        ]
        parts += ["## Runs", "\n".join(listed)]
    if said["sessions"]:
        listed = [f"- `{s['path']}`: {s['trials']} trials, {s['status']}" for s in said["sessions"]]
        parts += ["## Calibrations", "\n".join(listed)]
    if out := [row for row in said["inputs"] if not row["here"]]:
        rows = [
            f"- `{r['path']}` (licence {r['license'] or 'none stated'}, sha256 `{r['sha256'][:12]}`): "
            f"get it from {r['get']}"
            for r in out
        ]
        parts += [
            "## Inputs left out",
            "They have no licence that lets anyone share them, or they were not asked. Put each one "
            "back at its place to play the runs again.",
            "\n".join(rows),
        ]
    if said["closed_because"]:
        parts += [
            "## Not to be shared as it is",
            "\n".join(f"- {why}" for why in said["closed_because"]),
        ]
    parts += [
        "## Read and check it",
        "- `hmp verify <this folder>` says whether it is whole and unchanged.\n"
        "- `hmp status <this folder>` lists its runs, `hmp replay runs/<name>` plays one again.\n"
        "- The tables are Parquet files and the fields are Zarr stores, which open without HydroModPy.",
    ]
    atomic_write_text(file, "\n\n".join(parts) + "\n")


def _write_crate(root: Path, study: Study, title: str, said: dict, files: list[dict]) -> None:
    """Write the RO-Crate of an archive, which says again what `archive.json` says.

    Parameters
    ----------
    root : Path
        Folder of the archive.
    study : Study
        Description of the study.
    title : str
        Title of the archive.
    said : dict
        Content of `archive.json`.
    files : list[dict]
        Rows of the files.
    """
    persons = []
    for index, name in enumerate(study.creators):
        family, _, given = name.partition(",")
        person = {"@id": f"#author-{index}", "@type": "Person", "name": name.strip()}
        person |= {"familyName": family.strip()} if family.strip() else {}
        person |= {"givenName": given.strip()} if given.strip() else {}
        persons.append(person)
    whole = {
        "@id": "./",
        "@type": "Dataset",
        "name": title,
        "description": study.objective or f"Archive of HydroModPy: {title}",
        "datePublished": said["made_at"],
        "license": study.license or "none stated",
        "keywords": ", ".join(study.keywords) or None,
        "identifier": study.doi,
        "author": [{"@id": one["@id"]} for one in persons] or None,
        "hydromodpy:withheldInputs": [
            {k: row[k] for k in ("name", "path", "sha256", "license", "get")}
            for row in said["inputs"]
            if not row["here"]
        ]
        or None,
    }
    versions = sorted({row["hydromodpy"] for row in said["runs"] if row["hydromodpy"]})
    software = {
        "@id": "#software-hydromodpy",
        "@type": "SoftwareApplication",
        "name": "HydroModPy",
        "softwareVersion": ", ".join(versions) or None,
        "url": SOFTWARE_URL,
    }
    parts, entities = [], []
    for row in said["runs"]:
        folder = root / row["path"]
        content = manifest_of(folder)["content"] if sealed(folder) else digests(folder)
        inside = [f"{row['path']}/{name}" for name in content if (folder / name).exists()]
        parts.append(f"{row['path']}/")
        entities.append(
            {
                "@id": f"{row['path']}/",
                "@type": "Dataset",
                "name": row["name"],
                "identifier": row["run_id"],
                "dateCreated": row["started_at"],
                "hydromodpy:status": row["status"],
                "hydromodpy:label": row["label"],
                "hydromodpy:labelReason": row["reason"],
                "hasPart": [{"@id": name} for name in inside],
            }
        )
        entities += [
            _file_entity(name, content[name.removeprefix(f"{row['path']}/")]) for name in inside
        ]
    for row in files:
        parts.append(row["path"])
        entities.append(_file_entity(row["path"], row))
    parts += [CARD, FILES]
    entities += [
        {"@id": name, "@type": "File", "name": name, "encodingFormat": media_type(name)}
        for name in (CARD, FILES)
    ]
    whole["hasPart"] = [{"@id": name} for name in parts]
    about = {"@id": CRATE, "@type": "CreativeWork", "about": {"@id": "./"}}
    about |= {"conformsTo": {"@id": RO_CRATE}}
    terms = ("status", "label", "labelReason", "withheldInputs")
    context = [f"{RO_CRATE}/context", {f"hydromodpy:{one}": f"{TERMS_URL}{one}" for one in terms}]
    graph = [about, whole, software, *persons, *entities]
    graph = [{k: v for k, v in entity.items() if v is not None} for entity in graph]
    atomic_write_text(
        root / CRATE, canonical_json({"@context": context, "@graph": graph}, indent=2) + "\n"
    )


def _file_entity(name: str, info: Mapping) -> dict:
    """The RO-Crate entity of one file.

    Parameters
    ----------
    name : str
        Path from the folder of the archive.
    info : Mapping
        Its `sha256` and its `bytes`.

    Returns
    -------
    dict
        Entity of type `File`.
    """
    zarr = any(part.endswith(".zarr") for part in PurePosixPath(name).parts)
    return {
        "@id": name,
        "@type": "File",
        "name": PurePosixPath(name).name,
        "encodingFormat": "application/octet-stream" if zarr else media_type(name),
        "sha256": info["sha256"],
        "contentSize": info["bytes"],
    }
