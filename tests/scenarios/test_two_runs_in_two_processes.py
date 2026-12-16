"""Two runs of one project are played by two ``hmp run`` processes, then replayed together.

The root is short and the project name is padded, so the project folder is 99 characters
long, the longest root a project keeps below the Windows path limit. One project, played in
order:
1. Two documents of the steady island that differ by their recharge are written as two
   JSON run requests and played by two ``hmp run`` processes started together. Both exit 0.
2. Two runs completed under ``runs/``, each sealed in version 4 with nothing to repair,
   two different request ids, ``status`` lists both, the index lock and the temporary
   files of the project are gone, the mesh sits once in the product store and both runs
   cite its key, and no path of the project is longer than the Windows limit.
3. Both runs are replayed by two ``hmp replay`` processes started together. Both exit 0
   and each replay is class ``bit`` in its lineage.
4. A process still alive when the test ends is stopped by a signal, then killed after 10 s.
"""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import hydromodpy as hmp
from hydromodpy.core.io.filesystem import PROJECT_TREE_DEPTH, WINDOWS_PATH_LIMIT
from hydromodpy.results.products.cited import read_cited
from hydromodpy.results.products.store import ProductStore, products_root
from hydromodpy.results.record.manifest import read_seal, seal_problems
from hydromodpy.solver.modflow_common.binaries import exe_filename
from tests.scenarios.factory import island_files, write_project
from tests.scenarios.launcher import link_binaries

SCHEMA = "hydromodpy.request.v1"
PROJECT_PATH_LENGTH = WINDOWS_PATH_LIMIT - PROJECT_TREE_DEPTH
RECHARGES = {"one": 1.0, "two": 2.0}
TIMEOUT_S = 240


def _together(
    commands: Mapping[str, Sequence[str]], env: Mapping[str, str], logs: Path
) -> dict[str, dict[str, Any]]:
    """Start one ``hmp`` process per key at once, wait for all, and return the data each printed."""
    processes: dict[str, subprocess.Popen[str]] = {}
    try:
        for key, args in commands.items():
            argv = [sys.executable, "-m", "hydromodpy", *args, "--format", "json", "-q"]
            err = (logs / f"{key}.{args[0]}.err").open("w", encoding="utf-8")
            processes[key] = subprocess.Popen(
                argv, env=dict(env), stdout=subprocess.PIPE, stderr=err, text=True
            )
            err.close()
        printed = {}
        for key, process in processes.items():
            out, _ = process.communicate(timeout=TIMEOUT_S)
            err_text = (logs / f"{key}.{commands[key][0]}.err").read_text(encoding="utf-8")
            assert process.returncode == 0, f"{key}: exit {process.returncode}\n{err_text[-4000:]}"
            printed[key] = json.loads(out)["data"]
        return printed
    finally:
        for process in processes.values():
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def _documents() -> dict[str, dict[str, Any]]:
    """Return the steady island twice, each with its own recharge, so the requests differ.

    The island reads no user file: a replay pins the files a run read, and the piezometry
    files of ``calage`` are not among what it pins today.
    """
    base = tomllib.loads(island_files("calage")["project.toml"])
    base["data"]["types"] = ["oceanic", "recharge"]
    del base["data"]["piezometry"]
    documents = {}
    for name, value in RECHARGES.items():
        document = copy.deepcopy(base)
        document["data"]["recharge"]["sources"][0]["values"] = [value]
        documents[name] = document
    return documents


def _project_name(root: Path) -> str:
    """Return the project name that makes ``<root>/acme/projects/<name>`` 99 characters long."""
    room = PROJECT_PATH_LENGTH - len(str(root / "acme" / "projects")) - 1
    assert 8 <= room <= 40, (
        f"the root {root} leaves {room} characters for the project name, which needs 8 to 40: "
        "point TMPDIR at a shorter folder"
    )
    return "island-" + "x" * (room - len("island-"))


def test_two_runs_in_two_processes(scenario_env: dict[str, str], scenario_cache: Path) -> None:
    link_binaries(scenario_cache, tuple(exe_filename(s) for s in ("mf6", "libmf6")))
    root = Path(tempfile.mkdtemp(prefix="h", dir=tempfile.gettempdir())).resolve()
    logs = Path(tempfile.mkdtemp(prefix="hmp-logs-")).resolve()
    try:
        name = _project_name(root)
        project = write_project(
            root / "acme" / "projects" / name,
            {"project.toml": island_files("calage")["project.toml"]},
        )
        assert len(str(project)) == PROJECT_PATH_LENGTH

        # 1. Two runs asked for together, in two processes.
        commands = {}
        for key, document in _documents().items():
            request = logs / f"{key}.json"
            request.write_text(
                json.dumps({"schema": SCHEMA, "config": document, "name": key}), encoding="utf-8"
            )
            commands[key] = ("run", str(request), "--base", str(project), "--no-display")
        outcomes = {k: o["result"] for k, o in _together(commands, scenario_env, logs).items()}
        assert {key: (o["status"], Path(o["run_dir"])) for key, o in outcomes.items()} == {
            key: ("completed", project / "runs" / key) for key in RECHARGES
        }

        # 2. What both runs left in the project.
        seals = {key: read_seal(Path(outcomes[key]["run_dir"])) for key in RECHARGES}
        assert {seal.manifest_version for seal in seals.values()} == {4}
        for key in RECHARGES:
            assert seal_problems(project / "runs" / key) == [], key
        assert len({seal.identity.request_id for seal in seals.values()}) == 2
        listed = hmp.status(workspace=project)
        assert {item.name: item.status for item in listed} == dict.fromkeys(RECHARGES, "completed")
        left = [
            path.relative_to(project).as_posix()
            for pattern in ("*.lock", "*.part")
            for path in (project / ".hmp").rglob(pattern)
        ]
        assert left == []
        stored = ProductStore(products_root(project)).entries()
        meshes = {entry.key for entry in stored if entry.kind == "mesh"}
        assert len(meshes) == 1, stored
        for key in RECHARGES:
            cited = {p.key for p in read_cited(project / "runs" / key) if p.kind == "mesh"}
            assert cited == meshes, key
        longest = max(len(str(path)) for path in project.rglob("*"))
        assert longest <= WINDOWS_PATH_LIMIT, longest

        # 3. Both replayed together, each reproduces its source to the bit.
        replays = {key: ("replay", key, "-w", str(project)) for key in RECHARGES}
        replayed = _together(replays, scenario_env, logs)
        for key, found in replayed.items():
            assert found["rel_dir"] == f"runs/{key}_v2"
            replay_dir = project / found["rel_dir"]
            replay = read_seal(replay_dir).lineage.replay
            assert replay is not None
            assert replay.of == seals[key].identity.sim_id
            assert replay.class_ == "bit", replay.model_dump(mode="json", by_alias=True)
            assert seal_problems(replay_dir) == []
    finally:
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(logs, ignore_errors=True)
