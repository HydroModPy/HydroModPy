"""The life of a run folder: claim it, say it is alive, seal it, or leave it failed.

A run is the folder `runs/<name>`, then `runs/<name>_v2`, `_v3`... for the next runs of the same
name. Making the folder claims it, so two processes never write in the same one. `outcome.json`
is the first file written and the last one rewritten:

    running -> completed | failed | stopped

`manifest.json` is the seal. It is written once the results are in place and holds one digest
per file and per Zarr array. A folder with a manifest is a completed run, and nothing in it
changes any more, except the entries of `NEVER_SEALED` (notes, figures, exports, publication).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hydromodpy.call import stop_flag_of
from hydromodpy.errors import PipelineError, StoreError, exit_code_for
from hydromodpy.io import file_lock, read_document, sha256_file, write_document
from hydromodpy.platform import check_root_length, death_is_proven, host_name
from hydromodpy.store import FORMAT

OUTCOME = "hydromodpy.outcome"
MANIFEST = "hydromodpy.manifest"

NEVER_SEALED = frozenset(
    {
        ".hmp",
        "attempts",
        "exports",
        "figures",
        "logs",
        "manifest.json",
        "notes.json",
        "outcome.json",
        "profile.parquet",
        "published.jsonl",
        "purged.json",
        "report",
    }
)
"""Entries of a run folder that may change after the seal."""

BEAT_S = 30.0
"""Seconds between two heartbeats of a run."""

SILENT_S = 6 * 3600.0
"""Silence past which a run of another host counts as dead: a mesh or a steady solve beats rarely."""


def now() -> str:
    """The UTC time, ISO 8601 to the second."""
    return datetime.now(UTC).replace(microsecond=0).isoformat()


@dataclass
class RunFolder:
    """A claimed run folder, open for writing by this process."""

    path: Path
    run_id: str
    started_at: str
    attempt: int = 1
    key: str | None = None  # the solution key, once the inputs are known
    facts: dict = field(default_factory=dict)  # what the seal keeps to label the run
    beaten: float = 0.0  # monotonic instant of the last heartbeat

    @property
    def name(self) -> str:
        """Name of the folder, `<name>` or `<name>_v2`."""
        return self.path.name


# -- opening ----------------------------------------------------------------------------------


def stem_of(name: str) -> str:
    """The name of a run without its version."""
    return re.sub(r"_v\d+$", "", name)


def versions(root: Path, name: str) -> list[Path]:
    """The run folders of a name, the oldest first."""
    pattern = re.compile(re.escape(stem_of(name)) + r"(?:_v(\d+))?")
    found = []
    for path in (Path(root) / "runs").glob(f"{stem_of(name)}*"):
        match = pattern.fullmatch(path.name)
        if match and path.is_dir():
            found.append((int(match.group(1) or 1), path))
    return [path for _, path in sorted(found)]


def claim(root: Path, name: str) -> Path:
    """Make the folder of a new run: `runs/<name>`, else the version after the last one."""
    check_root_length(root)
    (Path(root) / "runs").mkdir(parents=True, exist_ok=True)
    while True:
        # a neighbour may take a version between the listing and the mkdir: list again
        taken = versions(root, name)
        last = taken[-1].name if taken else None
        number = int(re.search(r"_v(\d+)$", last).group(1)) if last and last != stem_of(last) else 1
        path = Path(root) / "runs" / (f"{stem_of(name)}_v{number + 1}" if taken else name)
        try:
            path.mkdir()
        except FileExistsError:
            continue
        return path


def open_run(root: Path, name: str) -> RunFolder:
    """Claim a run folder and write its outcome as running."""
    run = RunFolder(claim(root, name), run_id=str(uuid.uuid4()), started_at=now())
    write_outcome(run, "running")
    return run


def unfinished(root: Path, name: str) -> Path | None:
    """The last run of a name that failed, was stopped, or whose process died."""
    stopped = [p for p in versions(root, name) if status_of(p) in ("failed", "stopped", "dead")]
    return stopped[-1] if stopped else None


def reopen(root: Path, name: str) -> RunFolder:
    """Open the last unfinished run of a name again, for a new attempt in the same folder.

    What the former attempt left to understand it (outcome, solver files, logs) goes under
    `attempts/<k>/`, and the notes stay. Its partial results are deleted: a solve starts from empty
    outputs.
    """
    # one process at a time: the second sees a run that is being solved, and refuses
    with file_lock(Path(root) / ".hmp" / "claim.lock"):
        path = unfinished(root, name)
        if path is None:
            raise PipelineError(
                f"no failed or stopped run named {name} under {Path(root) / 'runs'}, run it "
                "without --resume",
                code="E504",
            )
        # a process killed between two files leaves no outcome here: the last attempt has it, or none
        attempts = sorted((path / "attempts").glob("*"), key=lambda p: int(p.name))
        former = next(
            (doc for doc in map(outcome_of, (path, *reversed(attempts))) if doc),
            {"attempt": 0, "run_id": str(uuid.uuid4())},
        )
        kept = path / "attempts" / str(former["attempt"])
        kept.mkdir(parents=True, exist_ok=True)
        for entry in path.iterdir():
            if entry.name in ("outcome.json", "solver", "logs"):
                shutil.move(entry, kept / entry.name)
            elif entry.name not in ("attempts", "notes.json"):
                shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
        run = RunFolder(
            path, run_id=former["run_id"], started_at=now(), attempt=int(former["attempt"]) + 1
        )
        write_outcome(run, "running")
        return run


def same_solution(
    run: RunFolder, solver_files: bool = False, answer: Mapping[str, Any] | None = None
) -> Path | None:
    """Write the solution key of `run`, and give the completed run that has the same one.

    A completed run whose fields were purged is no answer, nor is one without its solver files when
    `solver_files` asks for them. `answer` is what the seal says of the answer of a calibration: a
    run that says something else would hide which session found these values. A run solved with this key right now is refused: the two would
    compute the same thing. One process at a time writes its key and looks, so the second sees the
    first.
    """
    with file_lock(run.path.parent.parent / ".hmp" / "claim.lock"):
        write_outcome(run, "running")
        return _twin_of(run, solver_files, answer)


def _twin_of(run: RunFolder, solver_files: bool, answer: Mapping[str, Any] | None) -> Path | None:
    for outcome in sorted(run.path.parent.glob("*/outcome.json")):
        path = outcome.parent
        other = outcome_of(path)
        if path == run.path or other.get("solution_key") != run.key:
            continue
        status = status_of(path)
        if status == "completed" and _holds_all(path, solver_files):
            if answer is None or _answer_of(path) == json.loads(json.dumps(answer)):
                return path
        if status == "running":
            raise PipelineError(
                f"{path.name} is computing the same solution now, wait for it or stop it with "
                f"`hmp stop {path}`",
                code="E507",
            )
    return None


def _answer_of(path: Path) -> dict | None:
    """What the seal of a run says of the calibration it answers, None when it answers none."""
    return json.loads((path / "manifest.json").read_text())["facts"].get("calibration")


def _holds_all(path: Path, solver_files: bool) -> bool:
    """Whether a completed run still has its fields, and its solver files when they are asked."""
    purged = path / "purged.json"
    gone = json.loads(purged.read_text())["names"] if purged.is_file() else []
    if any(not name.startswith("solver/") for name in gone):
        return False
    return not solver_files or (not gone and (path / "solver").is_dir())


def withdraw(run: RunFolder) -> None:
    """Give up a claim: the same solution is already there, so this folder has no reason to be."""
    if sealed(run.path):
        raise StoreError(f"{run.path} is sealed, a claim on it cannot be withdrawn", code="E800")
    shutil.rmtree(run.path)


# -- outcome ----------------------------------------------------------------------------------


def write_outcome(run: RunFolder, status: str, error: BaseException | None = None) -> None:
    """Write outcome.json: where the run is, on which process, and why it ended."""
    ended = status != "running"
    doc = {
        "run_id": run.run_id,
        "name": run.name,
        "attempt": run.attempt,
        "status": status,
        "started_at": run.started_at,
        "ended_at": now() if ended else None,
        "solution_key": run.key,
        "heartbeat": {"host": host_name(), "pid": os.getpid(), "at": now()},
        "error": None if error is None else " ".join(str(error).split()) or type(error).__name__,
        "exit_code": None if not ended else 0 if error is None else exit_code_for(error),
    }
    write_document(run.path / "outcome.json", doc, OUTCOME, str(FORMAT))
    run.beaten = time.monotonic()


def beat(run: RunFolder) -> None:
    """Say the run is alive, at most every `BEAT_S`. Each step of a run and of its solver calls it."""
    if time.monotonic() - run.beaten >= BEAT_S:
        write_outcome(run, "running")


def outcome_of(path: Path) -> dict:
    """The outcome document of a run folder, an empty one when it holds none."""
    try:
        return read_document(Path(path) / "outcome.json", OUTCOME)
    except FileNotFoundError:
        return {}


def status_of(path: Path) -> str:
    """`completed`, `running`, `failed`, `stopped`, or `dead` for a run whose process is gone.

    The seal decides: a manifest means completed, whatever the outcome says.
    """
    if sealed(path):
        return "completed"
    outcome = outcome_of(path)
    if not outcome:
        return "dead"
    if outcome["status"] != "running":
        return outcome["status"]
    pulse = outcome["heartbeat"]
    if "pid" not in pulse:  # `privacy --clean` dropped it, and it only cleans a run that is over
        return "dead"
    silence = datetime.now(UTC) - datetime.fromisoformat(pulse["at"])
    gone = death_is_proven(pulse["host"], pulse["pid"])
    elsewhere = pulse["host"] != host_name()
    return "dead" if gone or (elsewhere and silence.total_seconds() > SILENT_S) else "running"


# -- ending -----------------------------------------------------------------------------------


def sealed(path: Path) -> bool:
    """Whether a run folder is completed."""
    return (Path(path) / "manifest.json").is_file()


def refuse_a_sealed_run(path: Path) -> None:
    """Refuse to write in a completed run."""
    if sealed(path):
        raise StoreError(
            f"the run {Path(path).name} is sealed, its results do not change: run again under a "
            "new version",
            code="E803",
        )


def _unit_of(path: Path, folder: Path) -> str:
    """What a digest covers: the file itself, or the Zarr array it is a chunk of."""
    for parent in path.parents:
        if parent == folder:
            break
        description = parent / "zarr.json"
        if description.is_file() and '"node_type": "array"' in description.read_text():
            return parent.relative_to(folder).as_posix()
    return path.relative_to(folder).as_posix()


def digests(folder: Path) -> dict[str, dict]:
    """Size and SHA-256 of each file and each Zarr array of a run, but the ones never sealed."""
    units: dict[str, list[Path]] = {}
    for top in sorted(Path(folder).iterdir()):
        if top.name in NEVER_SEALED:
            continue
        for path in [top] if top.is_file() else sorted(p for p in top.rglob("*") if p.is_file()):
            units.setdefault(_unit_of(path, folder), []).append(path)
    out = {}
    for name, files in units.items():
        size = sum(p.stat().st_size for p in files)
        if len(files) == 1 and files[0].relative_to(folder).as_posix() == name:
            digest = sha256_file(files[0])
        else:
            h = hashlib.sha256()
            for p in files:
                h.update(f"{p.relative_to(folder / name).as_posix()} {sha256_file(p)}\n".encode())
            digest = h.hexdigest()
        out[name] = {"bytes": size, "sha256": digest}
    return out


def seal(run: RunFolder) -> None:
    """Write manifest.json, then the outcome as completed. The results do not change after."""
    refuse_a_sealed_run(run.path)
    stop_flag_of(run.path).unlink(missing_ok=True)
    doc = {
        "run_id": run.run_id,
        "name": run.name,
        "sealed_at": now(),
        "solution_key": run.key,
        "facts": run.facts,
        "content": digests(run.path),
    }
    write_document(run.path / "manifest.json", doc, MANIFEST, str(FORMAT))
    write_outcome(run, "completed")


def log_of(path: Path) -> Path:
    """The log of a run or a session, `logs/run.log`. It is not sealed: an export adds to it."""
    return Path(path) / "logs" / "run.log"


def fail(run: RunFolder, error: BaseException) -> None:
    """Write the outcome as failed, or as stopped when someone asked for it."""
    write_outcome(run, "stopped" if isinstance(error, KeyboardInterrupt) else "failed", error)


def manifest_of(path: Path) -> dict:
    """The manifest of a completed run, refused when the run never completed."""
    try:
        return read_document(Path(path) / "manifest.json", MANIFEST)
    except FileNotFoundError:
        raise StoreError(
            f"{path} has no manifest.json, so the run never completed ({status_of(path)})",
            code="E800",
        ) from None


def seal_problems(path: Path) -> list[str]:
    """One sentence per file or array that no longer matches the manifest. Empty when intact.

    What a purge took away is written in `purged.json`, so it is no problem.
    """
    written, found = manifest_of(path)["content"], digests(Path(path))
    purged_file = Path(path) / "purged.json"
    purged = set(json.loads(purged_file.read_text())["names"]) if purged_file.is_file() else set()
    out = [f"{n} is missing" for n in written if n not in found and n not in purged]
    out += [f"{n} was added after the seal" for n in found if n not in written]
    changed = [n for n in written if n in found and written[n]["sha256"] != found[n]["sha256"]]
    return out + [f"{n} changed after the seal" for n in changed]
