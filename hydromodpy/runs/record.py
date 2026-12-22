"""The life of a run folder: claim it, write its mesh and config, keep the solver files, seal.

A run folder is `runs/<name>`, then `runs/<name>_v2`, `_v3`... for the next runs of the same
name. Making the folder claims it. `outcome.json` is the first file written and the last
one rewritten: `running`, then `completed` or `failed`. `manifest.json` lists the sealed
files with their size and SHA-256.
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from hydromodpy.grid import Grid
from hydromodpy.io import atomic_write_text, sha256_file, write_document
from hydromodpy.solvers.forcing import APPLIED_FORCING

OUTCOME = "hydromodpy.outcome"
MANIFEST = "hydromodpy.manifest"
VERSION = "1"
SEALED = (
    APPLIED_FORCING,
    "config.toml",
    "fields.zarr",
    "final_state",
    "mesh",
    "solver",
    "tables.parquet",
)
"""Files and folders of a run the manifest lists."""


class Persistence(BaseModel):
    """[simulation.results.persistence] how the fields are kept."""

    model_config = ConfigDict(extra="forbid")
    field_precision: Literal["compact", "exact"] = Field(
        "compact", description="compact: float32 at 16 mantissa bits."
    )


class ResultsOptions(BaseModel):
    """[simulation.results] what the run folder keeps."""

    model_config = ConfigDict(extra="forbid")
    keep_solver_files: bool = Field(
        False, description="Keep the solver input and output files under solver/."
    )
    persistence: Persistence = Field(default_factory=Persistence)


@dataclass
class RunFolder:
    """A claimed run folder and what its outcome document says."""

    path: Path
    name: str
    sim_id: str
    started_at: str
    facts: dict = field(default_factory=dict)


def now() -> str:
    """The UTC time, ISO 8601 to the second."""
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def claim(root: Path, name: str) -> Path:
    """Make the folder of a new run: `runs/<name>`, else the next free `<name>_v<N>`."""
    runs = Path(root) / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"_v\d+$", "", name)
    taken = [
        int(m.group(1))
        for p in runs.iterdir()
        if (m := re.fullmatch(re.escape(stem) + r"_v(\d+)", p.name))
    ]
    first = max([1, *taken]) + 1
    # a neighbour thread may take a version between the listing and the mkdir: try the next
    for candidate in [name, *(f"{stem}_v{k}" for k in range(first, first + 1000))]:
        try:
            (runs / candidate).mkdir()
        except FileExistsError:
            continue
        return runs / candidate
    raise FileExistsError(f"a thousand runs named {stem} are taken in {runs}, rename the run")


def outcome(run: RunFolder, status: str, error: str | None = None) -> None:
    """Write outcome.json: the status of the run, who ran it and when."""
    doc = {
        "sim_id": run.sim_id,
        "name": run.name,
        "status": status,
        "started_at": run.started_at,
        "ended_at": None if status == "running" else now(),
        "host": socket.gethostname(),
        "pid": os.getpid(),
        "error": error,
    }
    write_document(run.path / "outcome.json", doc, OUTCOME, VERSION)


def open_run(root: Path, name: str, config_text: str | None = None) -> RunFolder:
    """Claim a run folder, write outcome.json as running, then the config of the run."""
    path = claim(root, name)
    run = RunFolder(path=path, name=path.name, sim_id=str(uuid.uuid4()), started_at=now())
    outcome(run, "running")
    if config_text is not None:
        atomic_write_text(path / "config.toml", config_text)
    return run


FACE_COLUMNS = ("family", "cell_a", "cell_b", "node_a", "node_b", "zone_left", "zone_right")
"""Columns of the face rows in mesh.npz: the two cells and two nodes of each face, and the zones on its sides."""


def write_mesh(run: RunFolder, grid: Grid) -> Path:
    """mesh/mesh.npz: the grid arrays (vertices, cells, centres), the river chains and the face rows."""
    folder = run.path / "mesh"
    folder.mkdir(exist_ok=True)
    chains = grid.chains
    arrays = {
        "vertices": np.asarray(grid.vertices, dtype=np.float64),
        "connectivity": np.asarray(grid.cells),
        "centers": np.asarray(grid.centres, dtype=np.float64),
        "chain_id": np.asarray([c.chain_id for c in chains], dtype=np.int64),
        "chain_length": np.asarray([len(c.cells) for c in chains], dtype=np.int64),
        "chain_cells": (
            np.concatenate([np.asarray(c.cells, dtype=np.int64) for c in chains])
            if chains
            else np.zeros(0, dtype=np.int64)
        ),
    }
    if grid.faces is not None:
        arrays |= {f"faces/{name}": getattr(grid.faces, name) for name in FACE_COLUMNS}
    if grid.cell_zone is not None:
        arrays["cell_zone"] = np.asarray(grid.cell_zone)
    np.savez(folder / "mesh.npz", **arrays)
    return folder / "mesh.npz"


def write_layers(run: RunFolder, layers: dict) -> None:
    """tables.parquet/<name>.parquet: each GeoDataFrame as GeoParquet with a bbox column."""
    folder = run.path / "tables.parquet"
    folder.mkdir(exist_ok=True)
    for name, frame in layers.items():
        frame.to_parquet(folder / f"{name}.parquet", write_covering_bbox=True)


def keep_solver(run: RunFolder, folder: Path | None, keep: bool = True) -> Path | None:
    """Move the work folder of a solver into `solver/<name>`, or drop it. Return where it is."""
    if folder is None or not Path(folder).exists():
        return None
    work = Path(folder).parent
    target = None
    if keep:
        target = run.path / "solver" / Path(folder).name
        target.parent.mkdir(exist_ok=True)
        shutil.move(str(folder), str(target))
    shutil.rmtree(work, ignore_errors=True)
    return target


def digest(path: Path) -> tuple[int, str]:
    """Size and SHA-256 of a file, or of the sorted files of a folder."""
    if path.is_file():
        return path.stat().st_size, sha256_file(path)
    import hashlib

    h, size = hashlib.sha256(), 0
    for f in sorted(p for p in path.rglob("*") if p.is_file()):
        size += f.stat().st_size
        h.update(str(f.relative_to(path)).encode())
        h.update(sha256_file(f).encode())
    return size, h.hexdigest()


def seal(run: RunFolder, facts: dict | None = None) -> None:
    """Write manifest.json, then outcome.json as completed. Nothing is written after."""
    artifacts = []
    for name in SEALED:
        p = run.path / name
        if p.exists():
            size, sha = digest(p)
            artifacts.append(
                {
                    "path": name,
                    "format": "directory" if p.is_dir() else p.suffix.lstrip("."),
                    "bytes": size,
                    "sha256": sha,
                }
            )
    doc = {
        "sim_id": run.sim_id,
        "name": run.name,
        "sealed_at": now(),
        "artifacts": artifacts,
        "facts": {**run.facts, **(facts or {})},
    }
    write_document(run.path / "manifest.json", doc, MANIFEST, VERSION)
    outcome(run, "completed")


def fail(run: RunFolder, error: BaseException) -> None:
    """Write outcome.json as failed, or aborted for a stop or Ctrl-C, with its one-line message."""
    status = "aborted" if isinstance(error, KeyboardInterrupt) else "failed"
    outcome(run, status, " ".join(str(error).split()) or type(error).__name__)
