"""Copy the files a run read into its exports, as they are.

``[[export]] variable = "inputs"`` asks for the files ``inputs.json`` lists:
the DEM, a SIM2 grid, a station CSV. They are copied byte for byte under
``exports/inputs/`` with the name they have in the cache, so a portal receives
the forcings a run of ``mode = "prepare"`` loaded. The cache sidecar of a file
goes with it, as ``<file>.json``, because it holds what the file does not say:
the unit of a station table, its station code and position, the CRS of a box. Each copy is checked against
the digest the seal recorded, so a cache file that changed since the run is
refused rather than handed out under the name of the run.

The files are read from the workspace cache, found as a replay finds them, so
the export needs that cache. ``hmp publish`` carries them with the run instead.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from hydromodpy.core.exceptions import ExportError
from hydromodpy.core.io.file_digest import sha256_of
from hydromodpy.core.state.portable import decode_workspace_path
from hydromodpy.core.workspace.resolve import locate_workspace_root
from hydromodpy.results.record.manifest import InputEntry, sealed_in_run
from hydromodpy.results.record.record import read_inputs
from hydromodpy.results.storage.contract import RUN_INPUTS_FILENAME
from hydromodpy.schema.sources import sidecar_path

INPUT_FILES = "inputs"
"""The export name of the files a run read, and the folder they are copied to."""


def copied_inputs(run_dir: Path) -> list[InputEntry]:
    """Return the entries of ``inputs.json`` that name a file, empty when there is none."""
    if not (Path(run_dir) / RUN_INPUTS_FILENAME).is_file():
        return []
    document = read_inputs(run_dir)
    return [entry for entry in document.inputs if entry.path and not sealed_in_run(entry)]


def copy_input_files(run_dir: Path, dest: Path) -> list[Path]:
    """Copy each file the run read into *dest*, with its cache sidecar, and return the copies.

    Raises
    ------
    ExportError
        A file the workspace no longer holds, or whose bytes are no longer the
        ones the run read.
    """
    run_dir = Path(run_dir)
    project_root = run_dir.parent.parent
    workspace = locate_workspace_root(project_root) or project_root
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for entry in copied_inputs(run_dir):
        source = decode_workspace_path(workspace, entry.path)
        if not source.is_file():
            raise ExportError(
                f"{entry.variable} read {entry.path}, which is no longer at {source}. "
                "The export copies the files from the workspace cache: fetch them again "
                "with the same run, or copy the run with its inputs by 'hmp publish'."
            )
        if entry.sha256 is not None and sha256_of(source) != entry.sha256:
            raise ExportError(
                f"{source} is no longer the file {entry.variable} read: its digest differs "
                "from the one inputs.json recorded. Run again to read the new file."
            )
        target = dest / source.name
        if target in written:
            target = dest / f"{entry.variable.replace(':', '_')}_{source.name}"
        shutil.copy2(source, target)
        if sidecar_path(source).is_file():
            shutil.copy2(sidecar_path(source), sidecar_path(target))
        written.append(target)
    return written


__all__ = ["INPUT_FILES", "copied_inputs", "copy_input_files"]
