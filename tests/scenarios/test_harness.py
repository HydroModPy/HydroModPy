"""The harness without a solver run: the scenario list, factory, environment and launcher."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from hydromodpy.catchment.terrain.registry import terrain_engines
from hydromodpy.mesh.registry import mesh_engines
from hydromodpy.results.exporters.registry import export_formats
from hydromodpy.solver.base.registry import solvers
from tests.scenarios.factory import (
    ISLAND_VARIANTS,
    files_digest,
    island_files,
    tree_digest,
    write_project,
)
from tests.scenarios.launcher import (
    Scenario,
    find_targets,
    isolated_env,
    link_binaries,
    play,
)

pytestmark = pytest.mark.fast

HERE = Path(__file__).resolve().parent

# The thirty-two scenarios, in the order of what they cover. A new scenario
# file gets its line here.
SCENARIOS: tuple[str, ...] = (
    "test_backends_write_what_they_declare.py",
    "test_transport_chains.py",
    "test_initial_states.py",
    "test_the_global_backend.py",
    "test_lakes_rivers_and_wells_write_their_series.py",
    "test_terrain_comes_from_the_store.py",
    "test_products_come_from_the_store.py",
    "test_url_source_fills_the_cache.py",
    "test_the_data_cache_is_its_sidecars.py",
    "test_call_environment.py",
    "test_a_document_is_checked_as_it_is_written.py",
    "test_an_older_file_loads_through_the_register.py",
    "test_a_request_is_played_once.py",
    "test_a_run_prepares_its_domain.py",
    "test_a_run_stops_resumes_and_chains.py",
    "test_a_run_replays_and_is_classed.py",
    "test_exports_are_delivered.py",
    "test_a_run_exports_every_format.py",
    "test_a_calibration_reruns_its_trials.py",
    "test_a_parallel_calibration_fills_its_workers.py",
    "test_a_promoted_run_carries_its_objective.py",
    "test_runs_weigh_what_their_level_keeps.py",
    "test_a_copy_is_published_and_the_index_is_shared.py",
    "test_a_run_and_a_session_report_themselves.py",
    "test_a_run_readme_says_what_it_does_not_give.py",
    "test_a_sites_plan_and_a_two_layer_budget.py",
    "test_a_run_holds_on_a_shared_install.py",
    "test_the_read_verbs_play_a_basin.py",
    "test_a_run_over_http.py",
    "test_two_runs_in_two_processes.py",
    "test_a_run_follows_its_short_path.py",
    "test_a_lab_run_is_the_run_of_its_file.py",
)

# A row that plays the default of its registry writes nothing to select it.
DEFAULT = "default"

# For each name a registry ships, the scenario that plays it and the spelling
# that selects it in that file. A solver is selected by its TOML name, not by
# its registry id, so the spelling is given and not deduced.
PLAYED_BY: dict[str, dict[str, tuple[str, str]]] = {
    "solvers": {
        "flow_modflow6": ("test_backends_write_what_they_declare.py", '"modflow6"'),
        "flow_modflow_nwt": ("test_backends_write_what_they_declare.py", '"modflow_nwt"'),
        "flow_boussinesq": ("test_backends_write_what_they_declare.py", '"boussinesq"'),
        "flow_linear_reservoir": ("test_the_global_backend.py", '"linear_reservoir"'),
        "transport_modflow6": ("test_transport_chains.py", '"gwt"'),
        "transport_modflow6_prt": ("test_transport_chains.py", '"modflow6_prt"'),
        "transport_modpath": ("test_transport_chains.py", '"modpath"'),
        "transport_mt3dms": ("test_transport_chains.py", '"mt3dms"'),
    },
    "mesh_engines": {
        "regular": ("test_backends_write_what_they_declare.py", DEFAULT),
        "triangle": ("test_backends_write_what_they_declare.py", "TRIANGLE_MESH"),
        "voronoi": ("test_backends_write_what_they_declare.py", '"voronoi"'),
        # The basin deduces the catchment mesh from its global backend.
        "catchment": ("test_the_global_backend.py", DEFAULT),
    },
    "terrain_engines": {
        "whitebox_workflows": ("test_terrain_comes_from_the_store.py", DEFAULT),
        "numpy_d8": ("test_terrain_comes_from_the_store.py", '"numpy_d8"'),
    },
    "export_formats": {
        "csv": ("test_a_run_exports_every_format.py", '"csv"'),
        "netcdf": ("test_a_run_exports_every_format.py", '"netcdf"'),
        "geotiff": ("test_a_run_exports_every_format.py", '"geotiff"'),
        "geopackage": ("test_a_run_exports_every_format.py", '"geopackage"'),
        "shapefile": ("test_a_run_exports_every_format.py", '"shapefile"'),
        "vtu": ("test_a_run_exports_every_format.py", '"vtu"'),
        "rocrate": ("test_a_run_exports_every_format.py", '"rocrate"'),
    },
}

REGISTRIES = {
    "solvers": solvers,
    "mesh_engines": mesh_engines,
    "terrain_engines": terrain_engines,
    "export_formats": export_formats,
}


def test_the_scenarios_are_the_thirty_two_named():
    found = {p.name for p in HERE.glob("test_*.py")} - {Path(__file__).name}
    assert len(SCENARIOS) == 32
    assert len(set(SCENARIOS)) == len(SCENARIOS)
    assert found == set(SCENARIOS)


@pytest.mark.parametrize("registry", sorted(REGISTRIES))
def test_every_backend_and_engine_is_played(registry):
    rows = PLAYED_BY[registry]
    assert set(rows) == set(REGISTRIES[registry].names(shipped_only=True))
    for name, (scenario, spelling) in rows.items():
        assert scenario in SCENARIOS, f"{name} is played by {scenario}, which is no scenario"
        if spelling == DEFAULT:
            continue
        text = (HERE / scenario).read_text(encoding="utf-8")
        assert spelling in text, f"{scenario} does not select {name} by {spelling}"


# Digests of the six islands, as the reference projects wrote them. A change of
# a project text changes its digest, so this table is edited with the text.
ISLAND_DIGESTS = {
    "gwt": "80ac9cd16a19744db23bbad38d101d4a06ce4f7c011d8e7bbf36d270c14eb95f",
    "nwt": "0ae5d4b30fe7af8a101c4d322f8c68be39349e8b8adad898084be003a2758dac",
    "boussinesq": "bb2a4e9375d70870bfc5446417d2e64e939b164349b87ebb85e607d66ad90777",
    "spinup": "093d228504b5200d14a20f3d62f38dee6ddbd48e625463bf3a74439a66e0aba9",
    "calage": "2374e241f3959575b6de8ac5ab25ed74ee6fb7b19c935d0e44236dd96ee11d7f",
    "calage_sy": "ec95707475f00bcfafd957502c53ab62c31f6d7faa61c1fee69d345811eff6cd",
}


def test_the_digest_table_names_every_variant():
    assert set(ISLAND_DIGESTS) == set(ISLAND_VARIANTS)


@pytest.mark.parametrize("variant", ISLAND_VARIANTS)
def test_the_factory_writes_each_island_as_the_references_did(variant, tmp_path):
    files = island_files(variant)
    root = write_project(tmp_path / variant, files)
    assert tree_digest(root) == ISLAND_DIGESTS[variant]
    assert files_digest(files) == ISLAND_DIGESTS[variant]


def test_an_unknown_variant_is_refused():
    with pytest.raises(KeyError):
        island_files("lake")


def test_two_writes_give_the_same_tree(tmp_path):
    for variant in ISLAND_VARIANTS:
        first = write_project(tmp_path / "a" / variant, island_files(variant))
        second = write_project(tmp_path / "b" / variant, island_files(variant))
        names = sorted(p.relative_to(first) for p in first.rglob("*") if p.is_file())
        assert names == sorted(p.relative_to(second) for p in second.rglob("*") if p.is_file())
        for name in names:
            assert (first / name).read_bytes() == (second / name).read_bytes()


def test_the_factory_refuses_a_folder_that_holds_files(tmp_path):
    (tmp_path / "old.txt").write_text("x", encoding="utf-8")
    with pytest.raises(FileExistsError):
        write_project(tmp_path, {"project.toml": ""})
    with pytest.raises(ValueError):
        write_project(tmp_path / "other", {"../outside.toml": ""})


def test_the_isolated_env_hides_the_user_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HMP_BIN", "/elsewhere/bin")
    monkeypatch.setenv("HMP_WORKSPACE", "/elsewhere/workspace")
    monkeypatch.setenv("XDG_CACHE_HOME", "/elsewhere/cache")
    monkeypatch.setenv("MPLCONFIGDIR", "/elsewhere/mpl")
    monkeypatch.setenv("PYTHONPATH", "/elsewhere/python")
    env = isolated_env(tmp_path / "home", tmp_path / "cache", tmp_path / "state", tmp_path / "tmp")
    kept = {k for k in env if k.startswith(("HMP_", "XDG_"))}
    assert kept == {
        "HMP_CACHE_HOME",
        "HMP_STATE_HOME",
        "HMP_NO_PROGRESS",
        "HMP_DETERMINISTIC_FETCHED_AT",
    }
    assert "MPLCONFIGDIR" not in env
    assert Path(env["HOME"]).parent == tmp_path
    assert Path(env["HMP_STATE_HOME"]).parent == tmp_path
    assert env["OPENBLAS_NUM_THREADS"] == "1"
    assert (Path(env["PYTHONPATH"]) / "hydromodpy" / "__init__.py").is_file()


def test_the_launcher_plays_a_command_that_runs_nothing(tmp_path, scenario_env, scenario_cache):
    scenario = Scenario(
        name="version",
        covers="the launcher on a command that runs nothing",
        files={},
        argv=("--version",),
        needs=(),
    )
    played = play(scenario, tmp_path / "play", scenario_env, scenario_cache)
    assert played.returncode == 0
    assert played.targets == ()
    assert "hydromodpy" in played.log.read_text(encoding="utf-8")


def test_a_scenario_that_outlives_its_timeout_is_killed(tmp_path, scenario_env, scenario_cache):
    scenario = Scenario(
        name="slow",
        covers="the timeout of the launcher",
        files={},
        python="import time; time.sleep(60)",
        needs=(),
        timeout_s=1.0,
    )
    played = play(scenario, tmp_path / "play", scenario_env, scenario_cache)
    assert played.returncode == 124
    assert "timeout" in played.log.read_text(encoding="utf-8")
    assert played.seconds < 30


def test_a_scenario_that_fetches_a_binary_is_refused(tmp_path):
    code = "import os, pathlib; pathlib.Path(os.environ['HMP_CACHE_HOME'], 'bin', 'mf6').touch()"
    scenario = Scenario(
        name="fetch",
        covers="the guard against a download",
        files={},
        python=code,
        needs=(),
    )
    # Its own cache and environment: the scenario writes a file in the cache, and the
    # shared one, which links the real binaries, must stay clean.
    cache = tmp_path / "cache"
    env = isolated_env(tmp_path / "home", cache, tmp_path / "state", tmp_path / "tmp")
    with pytest.raises(AssertionError, match="fetch a solver binary"):
        play(scenario, tmp_path / "play", env, cache)


def test_a_scenario_needs_one_way_to_run():
    with pytest.raises(ValueError):
        Scenario(name="none", covers="nothing", files={})
    with pytest.raises(ValueError):
        Scenario(name="both", covers="nothing", files={}, argv=("run",), python="pass")


def test_binaries_are_linked_one_by_one(tmp_path, monkeypatch):
    machine = tmp_path / "machine"
    machine.mkdir()
    for name in ("mf6", "libmf6.so", "mfnwt"):
        (machine / name).write_text(f"binary {name}", encoding="utf-8")
    (machine / ".manifest.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("HMP_BIN", str(machine))
    target = link_binaries(tmp_path / "cache", ("mf6", "libmf6.so"))
    assert sorted(p.name for p in target.iterdir()) == [".manifest.json", "libmf6.so", "mf6"]
    assert (target / "mf6").read_text(encoding="utf-8") == "binary mf6"
    assert not (target / "mf6").is_symlink()
    assert not target.is_symlink()
    if os.name == "posix":
        # Linux hard-links the file: same inode as the installed binary.
        assert (target / "mf6").stat().st_ino == (machine / "mf6").stat().st_ino
    with pytest.raises(pytest.skip.Exception):
        link_binaries(tmp_path / "cache", ("mf6", "mt3dusgs"))


def test_targets_are_found_by_their_files(tmp_path):
    run = tmp_path / "runs" / "a"
    session = tmp_path / "sessions" / "b"
    hidden = tmp_path / ".hmp" / "c"
    half = tmp_path / "runs" / "half"
    for folder, names in (
        (run, ("manifest.json", "fields.zarr")),
        (session, ("session.json", "trials.jsonl")),
        (hidden, ("manifest.json", "fields.zarr")),
        (half, ("manifest.json",)),
    ):
        folder.mkdir(parents=True)
        for name in names:
            (folder / name).write_text("", encoding="utf-8")
    assert find_targets(tmp_path) == (("run", "runs/a"), ("session", "sessions/b"))
