"""Find the runs of a project, ask their tables, compare them, free their disk and get them back."""

from __future__ import annotations

import json
import os
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.api import verbs
from hydromodpy.api.job import progress
from hydromodpy.call import Call
from hydromodpy.data import cache
from hydromodpy.errors import MeshError, NotFoundError, StoreError, UsageError
from hydromodpy.io import sha256_file
from hydromodpy.pipeline.replay import replay
from hydromodpy.pipeline.run import run
from hydromodpy.runs import catalog
from hydromodpy.runs.folder import open_run, seal_problems
from hydromodpy.runs.run import open
from tests.small_project import small
from tests.unit.run_folders import make_run


@pytest.fixture(scope="module")
def project(tmp_path_factory) -> Path:
    """Three runs of a small project: `dry`, `wet`, and `later` that starts from `dry`."""
    root = Path(os.environ["HMP_TEST_SCRATCH_ROOT"]) / f"catalog_{os.getpid()}"
    run(small(root, "run.name=dry", "run.keep_solver_files=true"))
    run(small(root, "run.name=wet", "model.K=1e-3 m/s"))
    run(small(root, "run.name=later", "run.first_period=transient", 'model.initial.run="dry"'))
    return root


def test_find_gives_the_newest_first_and_filters(project):
    assert [r.name for r in catalog.find(project)][-1] == "dry"
    assert {r.name for r in catalog.find(project)} == {"dry", "wet", "later"}
    assert [r.name for r in catalog.find(project, name="w*")] == ["wet"]
    assert catalog.find(project, status="failed") == []
    assert len(catalog.find(project, label="exploratory")) == 3
    key = open(project / "runs" / "wet").outcome()["solution_key"]
    assert [r.name for r in catalog.find(project, key=key)] == ["wet"]
    table = catalog.table(catalog.find(project)).set_index("run")
    assert table.loc["wet", "solver"] == "modflow6"
    assert table.loc["wet", "cells"] == 100
    assert table.loc["dry", "bytes"] > table.loc["wet", "bytes"]  # it kept its solver files


def test_the_newest_of_two_runs_started_in_one_second_comes_first(scratch):
    for name in ("b", "c", "a"):
        open_run(scratch, name)
    assert [r.name for r in catalog.find(scratch)] == ["a", "c", "b"]
    assert Path(progress(scratch)["run"]).name == "a"


def test_query_reads_the_tables_of_every_run(project):
    rows = catalog.query(
        project,
        "SELECT r.run, count(*) AS n FROM budgets b JOIN runs r USING (run_id) "
        "WHERE term = 'budget_recharge' GROUP BY ALL ORDER BY 1",
    )
    assert list(rows["run"]) == ["dry", "later", "wet"]
    assert set(rows["n"]) == {12}
    # a table no run holds is empty, with its columns
    assert catalog.query(project, "SELECT particle FROM particle_tracks").empty


def test_several_projects_are_read_together(project, scratch):
    """Two projects whose folders have one name are told apart by their paths."""
    other = scratch / "again" / project.name
    shutil.copytree(project / "runs" / "wet", other / "runs" / "copied")
    make_run(other, "alone")
    both = [project, other, project]  # a folder given twice is read once
    found = catalog.table(catalog.find(both))
    assert sorted(found["run"]) == ["alone", "copied", "dry", "later", "wet"]
    assert set(found["project"]) == {str(project.resolve()), str(other.resolve())}
    assert set(catalog.table(catalog.find(project))["project"]) == {project.name}
    # `copied` is `wet` under another name: its rows are counted once
    rows = catalog.query(both, "SELECT count(*) AS n FROM runs JOIN budgets USING (run_id)")
    alone = catalog.query(project, "SELECT count(*) AS n FROM budgets")
    more = catalog.query(
        other,
        "SELECT count(*) AS n FROM budgets b JOIN runs r USING (run_id) WHERE r.run = 'alone'",
    )
    assert rows["n"][0] == alone["n"][0] + more["n"][0]
    with pytest.raises(NotFoundError, match="no project folder at"):
        catalog.find([project, scratch / "nowhere"])


def test_a_note_is_kept_beside_the_seal(project):
    wet = open(project / "runs" / "wet")
    assert catalog.note_of(wet) is None
    catalog.note(wet, " the one of the paper ")
    catalog.note(wet, "drawn in it", key="figure 3")
    assert wet.notes() == {"note": "the one of the paper", "figure 3": "drawn in it"}
    assert seal_problems(wet.path) == []
    said = catalog.query(project, "SELECT run, note FROM runs WHERE note LIKE '%paper%'")
    assert said.values.tolist() == [["wet", "the one of the paper; figure 3: drawn in it"]]
    catalog.note(wet, "", key="figure 3")
    assert catalog.note(wet, "another one") == {"note": "another one"}
    assert catalog.note(wet, "") == {} and not (wet.path / "notes.json").exists()


def test_compare_shows_what_differs(project):
    dry, wet = (open(project / "runs" / n) for n in ("dry", "wet"))
    found = catalog.compare([dry, wet])
    assert set(found.loc["option"].index) == {"model.K", "run.keep_solver_files"}
    assert "version" not in found.index.get_level_values(0)
    lower = catalog.difference(wet, dry, "water_table_altitude")
    assert lower.dims == ("time", "face")
    assert float(lower.max()) < 0.0  # ten times more permeable: a lower water table everywhere


def test_purge_frees_the_fields_and_replay_gives_them_back(project):
    source = run(small(project, "run.name=purged", "model.Sy=0.06"))
    before = source.field("head").values.copy()
    freed = catalog.purge(source, ["budget_*", "head"])
    assert freed > 0
    assert seal_problems(source.path) == []
    assert source.table("budgets").shape[0] > 0
    source.field("ground_altitude")
    with pytest.raises(NotFoundError, match="hmp replay"):
        source.field("head")
    again = replay(source)[0]
    np.testing.assert_array_equal(again.field("head").values, before)


def test_trash_and_restore(project):
    dry = open(project / "runs" / "dry")
    with pytest.raises(StoreError, match="later started from dry"):
        catalog.trash(dry)
    away = catalog.trash(dry, force=True)
    assert away.parent == project / "trash"
    assert "dry" not in [r.name for r in catalog.find(project)]
    assert list(catalog.trashed(project)["run"]) == ["dry"]
    assert catalog.empty_trash(project, older_than_days=1) == []
    back = catalog.restore(project, "dry")
    assert seal_problems(back) == []
    assert catalog.trashed(project).empty


def test_collect_lists_before_it_deletes(project):
    listed = catalog.collect(project, solver_files_days=0, trash_days=0, dry_run=True)
    assert list(listed["what"]) == ["solver files"]
    assert (project / "runs" / "dry" / "solver").is_dir()
    catalog.collect(project, solver_files_days=0, trash_days=0)
    assert not (project / "runs" / "dry" / "solver").exists()
    assert seal_problems(project / "runs" / "dry") == []


# -- hand-made folders ------------------------------------------------------------------------


def test_a_broken_folder_is_said_and_left_out(scratch):
    make_run(scratch, "good")
    make_run(scratch, "bad")
    (scratch / "runs" / "bad" / "outcome.json").write_text("{")
    with pytest.warns(UserWarning, match="bad is left out"):
        assert [r.name for r in catalog.find(scratch)] == ["good"]


def test_a_quote_in_the_path_and_an_empty_project(scratch):
    odd = scratch / "l'eau d'ici"
    odd.mkdir()
    assert catalog.query(odd, "SELECT * FROM runs").empty
    assert catalog.query(odd, "SELECT * FROM budgets").empty
    make_run(odd)
    assert len(catalog.query(odd, "SELECT * FROM timeseries")) == 24


def test_find_is_fast_on_many_runs(scratch):
    make_run(scratch)
    model = json.loads((scratch / "runs" / "demo" / "outcome.json").read_text())
    for k in range(1000):
        folder = scratch / "runs" / f"r{k:04d}"
        folder.mkdir()
        (folder / "outcome.json").write_text(json.dumps(model | {"name": folder.name}))
        (folder / "manifest.json").write_text("{}")
    start = time.perf_counter()
    assert len(catalog.find(scratch, status="completed")) == 1001
    assert time.perf_counter() - start < 1.0


REFUSALS = {
    "a query that is no SQL": (lambda r: catalog.query(r, "SELEC 1"), UsageError, "query failed"),
    "one run compared": (lambda r: catalog.compare(catalog.find(r)[:1]), UsageError, "two runs"),
    "purge the mesh": (
        lambda r: catalog.purge(open(r / "runs/demo"), ["cell_area"]),
        NotFoundError,
        "it has budget_recharge, head",
    ),
    "restore a run that is not there": (
        lambda r: catalog.restore(r, "ghost"),
        NotFoundError,
        "no run 'ghost'",
    ),
}


@pytest.mark.parametrize("case", REFUSALS)
def test_refusals(case, scratch):
    act, error, words = REFUSALS[case]
    make_run(scratch)
    with pytest.raises(error, match=words):
        act(scratch)


def test_a_difference_needs_one_mesh(scratch):
    from tests.unit.run_folders import triangle_grid_of

    make_run(scratch)
    with pytest.raises(MeshError, match="different meshes"):
        catalog.difference(
            make_run(scratch, "a"), make_run(scratch, "b", triangle_grid_of()), "head"
        )


def test_clean_frees_the_old_data_no_run_cites_only_when_asked(scratch):
    done = make_run(scratch, "small").path
    data = scratch / "data" / "pet"
    data.mkdir(parents=True)
    for name in ("cited", "old"):
        (data / f"{name}.nc").write_text(name)
        cache.record(scratch / "data", data / f"{name}.nc", variable="pet", source="sim2",
                     fetched_at=datetime(2020, 1, 1, tzinfo=UTC))  # fmt: skip
    provenance = json.loads((done / "provenance.json").read_text())
    provenance["inputs"] = [{"path": "cited.nc", "sha256": sha256_file(data / "cited.nc")}]
    (done / "provenance.json").write_text(json.dumps(provenance))
    call = Call(root=scratch, data_root=scratch / "data")

    def freed(**asked) -> list[str]:
        return [Path(p).name for p in verbs.clean(str(scratch), call=call, **asked)["path"]]

    assert freed() == []
    assert freed(data_days=30, dry_run=True) == ["old.nc"] and (data / "old.nc").is_file()
    assert freed(data_days=30) == ["old.nc"]
    assert not (data / "old.nc").exists() and (data / "cited.nc").is_file()
