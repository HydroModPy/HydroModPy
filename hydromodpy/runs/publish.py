"""Give a run to someone else: a folder or an archive that stands alone.

    published = publish(run, "zenodo/nancon")
    verify(published)                        # [] when the copy is whole and offline
`publish` copies the sealed run under `runs/<name>/`, the redistributable inputs under
`inputs/`, and writes the RO-Crate, a `CITATION.cff` and the README. The copy replays with
the published folder as the project root.
"""

from __future__ import annotations

import getpass
import json
import mimetypes
import os
import shutil
import tarfile
import tomllib
import zipfile
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath

from hydromodpy.errors import StoreError, UsageError
from hydromodpy.io import atomic_write_text, canonical_json, sha256_file, write_document
from hydromodpy.platform import host_name
from hydromodpy.runs.folder import MANIFEST, digests, manifest_of, seal_problems, sealed
from hydromodpy.runs.identity import PROVENANCE, provenance_of
from hydromodpy.runs.label import label
from hydromodpy.runs.privacy import EMAIL, POSIX_PATH, SECRET, WINDOWS_PATH, clean, text_files
from hydromodpy.runs.run import Run
from hydromodpy.runs.run import open as open_run
from hydromodpy.runs.zarr_store import Study
from hydromodpy.store import FORMAT

CRATE, CITATION, INPUTS, RUNS = "ro-crate-metadata.json", "CITATION.cff", "inputs", "runs"
RO_CRATE_CONTEXT, RO_CRATE_CONFORMS = (
    "https://w3id.org/ro/crate/1.1/context",
    "https://w3id.org/ro/crate/1.1",
)
SOFTWARE_URL = "https://github.com/HydroModPy/HydroModPy"


def publish(
    run_or_runs: Run | Path | str | Iterable[Run | Path | str],
    target: Path | str,
    *,
    inputs: bool = True,
    archive: str | None = None,
    study: Study | Mapping | None = None,
    force: bool = False,
) -> Path:
    """Publish runs as a folder or an archive that stands alone and can go to Zenodo.

    A broken seal is refused with its problems.

    Parameters
    ----------
    run_or_runs : Run | Path | str | Iterable[Run | Path | str]
        Run or run folder, or several of them.
    target : Path | str
        Folder to write, or the archive file when `archive` is "tar" or "zip".
    inputs : bool, optional
        Whether to copy the redistributable inputs under `inputs/`.
    archive : str | None, optional
        "tar", "zip", or None for a folder.
    study : Study | Mapping | None, optional
        Description of the study, None to take the first `[study]` of the runs.
    force : bool, optional
        Whether to publish a run that never completed. A running one is always refused.

    Returns
    -------
    Path
        Path of the folder or of the archive written.

    Raises
    ------
    StoreError
        When a run cannot be published, the target already exists, or the copy still names the
        machine.
    UsageError
        When there is no run or `archive` is unknown.
    """
    items = [run_or_runs] if isinstance(run_or_runs, Run | Path | str) else list(run_or_runs)
    if not items:
        raise UsageError("no run to publish", code="E001")
    runs = [item if isinstance(item, Run) else open_run(item) for item in items]
    for run in runs:
        if sealed(run.path):
            problems = run.problems()
            if problems:
                msg = f"{run.name} has a broken seal: {'; '.join(problems)}. Run it again before publishing"
                raise StoreError(msg, code="E800")
        else:
            status = run.status
            if status == "running":
                raise StoreError(
                    f"{run.name} is still running, wait for it or stop it", code="E800"
                )
            if not force:
                msg = f"{run.name} is {status}, not completed: run it again, or publish what it holds with force=True"
                raise StoreError(msg, code="E800")
    if archive not in (None, "tar", "zip"):
        raise UsageError(f"archive={archive!r} is not 'tar' or 'zip'", code="E001")
    path = Path(target).expanduser()
    staged = None
    if archive is None:
        if path.exists() and any(path.iterdir()):
            msg = f"{path} already holds files, give an empty folder or another name"
            raise StoreError(msg, code="E804")
        path.mkdir(parents=True, exist_ok=True)
    else:
        suffix = ".tar" if archive == "tar" else ".zip"
        if path.suffix != suffix:
            path = path.with_suffix(suffix)
        if path.exists():
            raise StoreError(f"{path} already exists, give another name", code="E804")
        path.parent.mkdir(parents=True, exist_ok=True)
        staged = path.parent / f".{path.stem}.staging.{os.getpid()}"
        staged.mkdir()
    root = staged if staged is not None else path
    try:
        resolved = _build(root, runs, inputs=inputs, study=study)
        leaks = _leaks(root, resolved)
        if leaks:
            shown = "; ".join(leaks[:5]) + (" ..." if len(leaks) > 5 else "")
            msg = f"the published copy still names the machine: {shown}. Clean the run with `privacy` and `clean` first"
            raise StoreError(msg, code="E800")
    except BaseException:
        # the folder was absent or empty before, and a refused copy may hold a secret
        shutil.rmtree(root, ignore_errors=True)
        raise
    if staged is None:
        return path
    if archive == "tar":
        with tarfile.open(path, "w") as tar:
            tar.add(staged, arcname=path.stem)
    else:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zipped:
            for file in sorted(staged.rglob("*")):
                zipped.write(file, f"{path.stem}/{file.relative_to(staged).as_posix()}")
    shutil.rmtree(staged)
    return path


def _build(
    root: Path, runs: list[Run], *, inputs: bool, study: Study | Mapping | None
) -> Study | None:
    """Write the content of a published folder.

    Parameters
    ----------
    root : Path
        Folder to fill. Set in `runs.publish.publish`.
    runs : list[Run]
        Runs to copy under `runs/`. Set in `runs.publish.publish`.
    inputs : bool
        Whether to copy the redistributable inputs under `inputs/`.
    study : Study | Mapping | None
        Description of the study, None to take the first `[study]` of the runs.

    Returns
    -------
    Study | None
        Study used, None when there is none.
    """
    root.mkdir(parents=True, exist_ok=True)
    if not isinstance(study, Study):
        if study is not None:
            study = Study.model_validate(dict(study))
        else:
            study = next(
                (
                    Study.model_validate(r.config()["study"])
                    for r in runs
                    if r.config().get("study")
                ),
                None,
            )
    mapping: dict[str, str] = {}
    withheld: list[dict] = []
    seen: dict[str, str] = {}
    for run in runs:
        dst = root / RUNS / run.name
        shutil.copytree(run.path, dst)
        clean(dst)
        provenance = provenance_of(run.path)
        rows = []
        for row in provenance.get("inputs", []):
            out, dest = _input_row(root, run, row, copy=inputs, seen=seen)
            rows.append(out)
            mapping[row["path"]] = dest or f"{INPUTS}/{PurePosixPath(row['path']).name}"
            if out.get("path") is None:
                withheld.append(
                    {
                        "name": PurePosixPath(row["path"]).name,
                        "license": row.get("license"),
                        "get": out["get"],
                    }
                )
        document = {k: v for k, v in provenance.items() if k not in ("schema", "version")}
        write_document(
            dst / "provenance.json", {**document, "inputs": rows}, PROVENANCE, str(FORMAT)
        )
        config = dst / "config.toml"
        text = config.read_text(encoding="utf-8")
        shared = tomllib.loads(text).get("data", {}).get("folder")
        if shared is not None:  # the copy stands alone, so it keeps its data in itself
            mapping[shared] = "."
        for old, new in mapping.items():
            for quote in ('"', "'"):
                text = text.replace(f"{quote}{old}{quote}", f"{quote}{new}{quote}")
        config.write_text(text, encoding="utf-8")
        if sealed(run.path):
            # the copy rewrote its config and provenance, so its seal is issued again
            manifest = {
                k: v for k, v in manifest_of(run.path).items() if k not in ("schema", "version")
            }
            manifest["content"] = digests(dst)
            write_document(dst / "manifest.json", manifest, MANIFEST, str(FORMAT))
    _write_crate(root, runs, study, withheld)
    if study is not None and study.creators:
        _write_citation(root, study)
    _write_readme(root, runs, study, withheld)
    return study


def _input_row(
    root: Path, run: Run, row: dict, *, copy: bool, seen: dict
) -> tuple[dict, str | None]:
    """Copy one input file when its licence allows and rewrite its provenance row.

    Parameters
    ----------
    root : Path
        Published folder. Set in `runs.publish.publish`.
    run : Run
        Run the input belongs to. Set in `runs.publish._build`.
    row : dict
        One entry of the `inputs` list of the run provenance. Set in `runs.publish._build`.
    copy : bool
        Whether inputs are copied at all.
    seen : dict
        Destination by SHA-256 of the files already copied, updated in place. Set in
        `runs.publish._build`.

    Returns
    -------
    row : dict
        Row with its published path, or with a `get` hint when the file is left out.
    dest : str | None
        Path inside the published folder, None when the file is left out.
    """
    from hydromodpy.data.lock import UNDETERMINED_LICENSE, USER_FILE_SOURCE

    path = row["path"]
    absolute = PurePosixPath(path).is_absolute() or bool(WINDOWS_PATH.match(path))
    disk = Path(path) if absolute else run.path.parent.parent / path
    sha = row.get("sha256")
    dest = seen.get(sha)
    license = row.get("license")
    allows = (
        bool(license) and license != UNDETERMINED_LICENSE and not license.startswith("LicenseRef-")
    )
    if copy and dest is None and allows and disk.is_file():
        parts = PurePosixPath(path).parts
        name = (
            path if not absolute and ".." not in parts else f"{sha[:12]}-{PurePosixPath(path).name}"
        )
        dest = f"{INPUTS}/{name}"
        target = root / dest
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(disk, target)
        seen[sha] = dest
    if dest is not None:
        return {**row, "path": dest}, dest
    source = row.get("source")
    get = (
        f"the data source {source!r}"
        if source and source != USER_FILE_SOURCE
        else "the file the project named"
    )
    if not disk.is_file():
        get += "; the file is gone from this machine, fetch it again"
    return {**row, "path": None, "get": get}, None


def _write_crate(root: Path, runs: list[Run], study: Study | None, withheld: list[dict]) -> None:
    """Write the RO-Crate metadata of a published folder.

    Parameters
    ----------
    root : Path
        Published folder. Set in `runs.publish.publish`.
    runs : list[Run]
        Published runs. Set in `runs.publish.publish`.
    study : Study | None
        Description of the study, None when there is none. Set in `runs.publish._build`.
    withheld : list[dict]
        Inputs left out, each with `name`, `license` and `get`. Set in `runs.publish._build`.
    """
    persons, authors = [], []
    if study is not None:
        for index, name in enumerate(study.creators):
            family, _, given = name.partition(",")
            person = {"@id": f"#author-{index}", "@type": "Person", "name": name.strip()}
            if family.strip():
                person["familyName"] = family.strip()
            if given.strip():
                person["givenName"] = given.strip()
            persons.append(person)
            authors.append({"@id": person["@id"]})
    title = study.title if study is not None and study.title else runs[0].name
    parts = [{"@id": f"{RUNS}/{r.name}/"} for r in runs]
    if (root / INPUTS).is_dir():
        parts.append({"@id": f"{INPUTS}/"})
    parts.append({"@id": "README.md"})
    if (root / CITATION).is_file():
        parts.append({"@id": CITATION})
    root_entity = {"@id": "./", "@type": "Dataset", "name": title, "hasPart": parts}
    if study is not None:
        extra = {"description": study.objective, "license": study.license, "identifier": study.doi}
        root_entity |= {k: v for k, v in extra.items() if v}
        if authors:
            root_entity["author"] = authors
    if withheld:
        root_entity["hydromodpy:withheldInputs"] = withheld
    version = provenance_of(runs[0].path)["hydromodpy"]["version"]
    software = {"@id": "#software-hydromodpy", "@type": "SoftwareApplication"}
    software |= {"name": "HydroModPy", "softwareVersion": version, "url": SOFTWARE_URL}
    crate_entity = {"@id": CRATE, "@type": "CreativeWork", "about": {"@id": "./"}}
    crate_entity |= {"conformsTo": {"@id": RO_CRATE_CONFORMS}}
    graph = [root_entity, software, *persons, crate_entity]
    for run in runs:
        copy, rid = root / RUNS / run.name, f"{RUNS}/{run.name}"
        content = manifest_of(copy)["content"] if sealed(copy) else digests(copy)
        stamped = label(run)
        entity = {"@id": f"{rid}/", "@type": "Dataset", "name": run.name}
        entity |= {"identifier": run.run_id, "dateCreated": run.outcome().get("started_at")}
        entity |= {"hydromodpy:status": run.status, "hydromodpy:label": stamped.name}
        entity |= {
            "hydromodpy:labelReason": stamped.reason,
            "hasPart": [{"@id": f"{rid}/{n}"} for n in content],
        }
        graph.append(entity)
        graph += [_file_entity(f"{rid}/{n}", copy / n, info) for n, info in content.items()]
    for file in sorted(root.rglob("*")):
        if not file.is_file():
            continue
        rel = file.relative_to(root).as_posix()
        if rel.startswith(f"{RUNS}/") or rel == CRATE or _in_zarr(rel):
            continue
        graph.append(_file_entity(rel, file))
    document = {"@context": RO_CRATE_CONTEXT, "@graph": graph}
    atomic_write_text(root / CRATE, canonical_json(document, indent=2) + "\n")


def _file_entity(rel: str, path: Path, info: dict | None = None) -> dict:
    """Build the RO-Crate entity of one file.

    Parameters
    ----------
    rel : str
        Path relative to the published folder. Set in `runs.publish._write_crate`.
    path : Path
        File on disk. Set in `runs.publish._write_crate`.
    info : dict | None, optional
        Its `sha256` and `bytes`, None to compute them. Set in `runs.publish._write_crate`.

    Returns
    -------
    dict
        Entity of type `File`.
    """
    info = info or {"sha256": sha256_file(path), "bytes": path.stat().st_size}
    entity = {"@id": rel, "@type": "File", "name": PurePosixPath(rel).name}
    entity |= {"encodingFormat": "application/octet-stream" if ".zarr" in rel else media_type(rel)}
    return entity | {"sha256": info["sha256"], "contentSize": info["bytes"]}


def _in_zarr(rel: str) -> bool:
    """Tell whether a path lies in a Zarr store.

    Parameters
    ----------
    rel : str
        Relative path with `/`. Set in `runs.publish._write_crate`.

    Returns
    -------
    bool
        True when a part ends with `.zarr`.
    """
    return any(part.endswith(".zarr") for part in PurePosixPath(rel).parts)


def media_type(name: str) -> str:
    """Give the media type of a file from its suffix.

    Parameters
    ----------
    name : str
        File name or path. Set in `runs.publish._write_crate`.

    Returns
    -------
    str
        Media type, `application/octet-stream` when unknown.
    """
    suffix = PurePosixPath(name).suffix.lower()
    return MEDIA_TYPES.get(suffix) or mimetypes.guess_type(name)[0] or "application/octet-stream"


def _write_citation(root: Path, study: Study) -> None:
    """Write `CITATION.cff` from the study.

    Parameters
    ----------
    root : Path
        Published folder. Set in `runs.publish.publish`.
    study : Study
        Study with its creators. Set in `runs.publish._build`.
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


def _write_readme(root: Path, runs: list[Run], study: Study | None, withheld: list[dict]) -> None:
    """Write the README of a published folder.

    Parameters
    ----------
    root : Path
        Published folder. Set in `runs.publish.publish`.
    runs : list[Run]
        Published runs. Set in `runs.publish.publish`.
    study : Study | None
        Description of the study, None when there is none. Set in `runs.publish._build`.
    withheld : list[dict]
        Inputs left out, each with `name`, `license` and `get`. Set in `runs.publish._build`.
    """
    base = ""
    if len(runs) == 1 and (page := runs[0].path / "README.md").is_file():
        base = page.read_text(encoding="utf-8").rstrip() + "\n\n"
    title = study.title if study is not None and study.title else runs[0].name
    listed = "\n".join(
        f"- `runs/{r.name}`: label `{label(r).name}`, {label(r).reason} (status {r.status})"
        for r in runs
    )
    left = ""
    if withheld:
        rows = "\n".join(
            f"- `{i['name']}` (licence {i['license'] or 'none stated'}): get it from {i['get']}"
            for i in withheld
        )
        left = f"\n## Inputs left out\n\nTheir licence forbids redistribution, so they are not in this folder:\n\n{rows}\n"
    text = f"""{base}# {title}

This folder was published by HydroModPy and stands alone: the runs under `runs/`,
the input files under `{INPUTS}/` when their licence allows redistribution, and the
RO-Crate `{CRATE}` that describes all of it.

## Runs

{listed}
{left}
## Read and check it

- `hmp verify <this folder>` says whether it is whole and offline.
- A run reads with `hydromodpy.runs.open` on `runs/<name>`; its `config.toml` names
  `inputs/...`, so the folder itself is the project root and the replay needs no network.
"""
    atomic_write_text(root / "README.md", text)


def verify(folder: Path | str) -> list[str]:
    """The problems of a published folder, empty when it is whole and offline.

    Parameters
    ----------
    folder : Path | str
        Published folder.

    Returns
    -------
    list[str]
        Problems in words, empty when the folder is whole and offline.
    """
    root = Path(folder)
    crate_path = root / CRATE
    if not crate_path.is_file():
        return [f"{root} holds no {CRATE}, it is no published folder"]
    problems: list[str] = []
    crate = json.loads(crate_path.read_text(encoding="utf-8"))
    for entity in crate.get("@graph", []):
        if entity.get("@type") != "File":
            continue
        rid, path = entity["@id"], root / entity["@id"]
        if not path.exists():
            problems.append(f"{rid} is named by the crate and is missing")
        elif ".zarr" not in rid:
            if "sha256" in entity and sha256_file(path) != entity["sha256"]:
                problems.append(f"{rid} does not match the digest the crate gives")
            if "contentSize" in entity and path.stat().st_size != entity["contentSize"]:
                problems.append(f"{rid} is not the size the crate gives")
    for run_dir in sorted((root / RUNS).glob("*/")):
        if sealed(run_dir):
            problems += [f"{run_dir.name}: {p}" for p in seal_problems(run_dir)]
        else:
            problems.append(f"{run_dir.name}: has no manifest, the run it copies never completed")
        for row in provenance_of(run_dir).get("inputs", []):
            if row.get("path") is None:
                continue
            path = root / row["path"]
            if not path.is_file():
                problems.append(f"{run_dir.name}: the input {row['path']} is missing")
            elif sha256_file(path) != row["sha256"]:
                problems.append(f"{run_dir.name}: the input {row['path']} changed")
        config = tomllib.loads((run_dir / "config.toml").read_text(encoding="utf-8"))
        for value in _strings_of(config):
            if PurePosixPath(value).is_absolute() or WINDOWS_PATH.match(value):
                problems.append(f"{run_dir.name}/config.toml names the absolute path {value!r}")
    return problems


def _strings_of(value) -> Iterable[str]:
    """Walk a value and yield every string it holds.

    Parameters
    ----------
    value : object
        String, mapping, list, tuple or other value. Set in `runs.publish.verify`.

    Yields
    ------
    str
        Each string, at any depth.
    """
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for part in value.values():
            yield from _strings_of(part)
    elif isinstance(value, list | tuple):
        for part in value:
            yield from _strings_of(part)


def _leaks(root: Path, study: Study | None) -> list[str]:
    """List what a published copy still says of the machine.

    Parameters
    ----------
    root : Path
        Published folder. Set in `runs.publish.publish`.
    study : Study | None
        Study whose contact e-mail is allowed, None when there is none. From `runs.publish._build`.

    Returns
    -------
    list[str]
        One sentence per leak, empty when there is none.
    """
    root = Path(root).resolve()
    host, user = host_name(), getpass.getuser()
    allowed = {study.contact} if study is not None and study.contact else set()
    found = []
    for path in text_files(root):
        rel = path.relative_to(root).as_posix()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            where = f"{rel}:{number}"
            if host and len(host) >= 4 and host in line:
                found.append(f"{where} names the host {host}")
            if user and (f"/home/{user}/" in line or f"/Users/{user}/" in line):
                found.append(f"{where} names the user {user}")
            for match in POSIX_PATH.finditer(line):
                candidate = Path(match.group(0))
                if not candidate.is_absolute() or not candidate.is_relative_to(root):
                    found.append(f"{where} names the outside path {match.group(0)}")
            if WINDOWS_PATH.search(line):
                found.append(f"{where} names a Windows path")
            for mail in EMAIL.findall(line):
                if mail not in allowed:
                    found.append(f"{where} names the e-mail {mail}")
            if SECRET.search(line):
                found.append(f"{where} names a secret")
    return found


MEDIA_TYPES = dict(
    p.split(":")
    for p in ".cff:application/yaml .csv:text/csv .gpkg:application/geopackage+sqlite3 .html:text/html .json:application/json .jsonl:application/jsonl .log:text/plain .md:text/markdown .parquet:application/vnd.apache.parquet .tar:application/x-tar .tif:image/tiff .tiff:image/tiff .toml:application/toml .tsv:text/tab-separated-values .txt:text/plain .yaml:application/yaml .yml:application/yaml .zip:application/zip".split()
)
