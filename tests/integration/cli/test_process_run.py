"""``hmp process run`` invoked as an outside tool invokes it, from a folder with no workspace.

The gates of ``domain-build`` hold through the command too: the dispatcher, the logging and the
state home add no write outside the job folder, no host and no child process. ``domain-build`` is
the subject because it needs no Whitebox and no network. The terrain is a tilted plane of
20 x 20 cells of 25 m.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.model.domain.capability import DOMAIN_BUILD
from hydromodpy.schema.job.layout import ALLOWED_JOB_ENTRIES
from tests._helpers.geotiffs import write_geotiff
from tests._helpers.process_spies import (
    CHILD_PROCESSES_THE_JOB_SPAWNS,
    NETWORK_SPIES,
    WRITE_SPIES,
    is_local,
)

pytest.importorskip("rasterio")

pytestmark = pytest.mark.allow_subprocess

RUN_COMMAND = (
    "from hydromodpy.cli.main import main\n"
    "code = 0\n"
    "try:\n"
    "    main(['process', 'run', 'domain-build', sys.argv[1]])\n"
    "except SystemExit as exc:\n"
    "    code = exc.code or 0\n"
)


def _staged(tmp_path: Path) -> Path:
    rows, cols = np.indices((20, 20))
    dem = write_geotiff(
        tmp_path / "dem.tif",
        100.0 + 0.5 * cols + 0.25 * rows,
        origin=(300000.0, 6700500.0),
        cell=25.0,
        crs="EPSG:2154",
    )
    job = tmp_path / "job"
    job.mkdir()
    request = {
        "process": {"id": "domain-build", "version": "1.0.0"},
        "inputs": {
            "dem": {"href": str(dem)},
            "depth_model": {"kind": "constant_thickness", "thickness": 30.0},
        },
    }
    (job / "request.json").write_text(json.dumps(request), encoding="utf-8")
    return job


def _run(script: str, cwd: Path, *args: object, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", script, *map(str, args)], cwd=cwd, env=dict(os.environ, HMP_NO_PROGRESS="1", **env),
                          capture_output=True, text=True, timeout=600, check=False)  # fmt: skip


def test_the_command_writes_nowhere_but_the_job_folder_and_leaves_tmpdir_empty(tmp_path):
    """``filelock`` probes the temporary folder when the dispatcher imports it: one folder and
    one file, removed at once, and a refusal is taken as an answer. Those are the only paths
    written outside the job folder, and ``$TMPDIR`` is empty afterwards."""
    created, scratch, home, cwd = (tmp_path / n for n in ("created.json", "scratch", "home", "cwd"))
    for folder in (scratch, home, cwd):
        folder.mkdir()
    job = _staged(tmp_path)
    script = WRITE_SPIES + "import json, sys\n" + RUN_COMMAND + (
        "real_bopen(sys.argv[2], 'w').write(json.dumps(seen))\n"
        "sys.exit(code)\n"
    )  # fmt: skip

    completed = _run(script, cwd, job, created, TMPDIR=str(scratch), HOME=str(home))

    assert completed.returncode == 0, completed.stderr[-4000:]
    assert (job / "manifest.json").is_file()
    paths = [Path(entry).resolve() for entry in json.loads(created.read_text(encoding="utf-8"))]
    assert not DOMAIN_BUILD.writes_outside_jobdir
    outside = [p for p in paths if p != Path(os.devnull) and not p.is_relative_to(job.resolve())]
    beyond = [p for p in outside if not p.is_relative_to(scratch.resolve())]
    assert not beyond, f"the command writes into {beyond}"
    assert [list(folder.iterdir()) for folder in (scratch, home, cwd)] == [[], [], []]
    assert {entry.name for entry in job.iterdir()} <= ALLOWED_JOB_ENTRIES


def test_the_command_contacts_no_host_and_starts_only_the_accounted_children(tmp_path):
    seen, cwd = tmp_path / "seen.json", tmp_path / "cwd"
    cwd.mkdir()
    job = _staged(tmp_path)
    script = NETWORK_SPIES + RUN_COMMAND + (
        "open(sys.argv[2], 'w').write(json.dumps({'sentinel': sentinel, 'names': names, 'addrs': addrs, 'spawned': spawned}))\n"
        "sys.exit(code)\n"
    )  # fmt: skip

    completed = _run(script, cwd, job, seen)

    assert completed.returncode == 0, completed.stderr[-4000:]
    recorded = json.loads(seen.read_text(encoding="utf-8"))
    assert all(recorded["sentinel"].values()), "a spy caught nothing of the harness's own"
    hosts = {str(entry[0]) for entry in recorded["names"] + recorded["addrs"]}
    assert not {host for host in hosts if not is_local(host)}
    children = sorted({Path(argv[0] if isinstance(argv, list) else argv).name for argv in recorded["spawned"]})  # fmt: skip
    assert children == sorted(CHILD_PROCESSES_THE_JOB_SPAWNS)
