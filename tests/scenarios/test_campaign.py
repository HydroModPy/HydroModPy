"""Three small synthetic catchments played end to end by one campaign, then resumed.

The project is a synthetic site (a 300 m plane), a coarse regular mesh, steady state,
MODFLOW 6: each case solves in a few seconds. One site is made to fail (K = 0 m/s, refused
at load), so the campaign shows a failure as a row with its error, not an exception. A
second call resumes: only what is missing or changed is played. The result table is read
back as the input of a second campaign, and the GeoPackage opens in geopandas.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
import rasterio
from affine import Affine
from shapely.geometry import box

from hydromodpy.api.verbs import report
from hydromodpy.call import Call
from hydromodpy.campaign import cluster
from hydromodpy.campaign.run import last_word, run, run_project, words_of
from hydromodpy.campaign.sites import read, read_results
from hydromodpy.cli.main import main
from hydromodpy.config.load import load, read_assignments
from hydromodpy.errors import ConfigError, DisplayError, UsageError
from hydromodpy.runs.run import open
from tests.small_project import TEXT, small_file, write_record

PROJECT = """\
[run]
name = "campaign"

[study]
title = "Three synthetic catchments"

[site]
crs = "EPSG:2154"
synthetic = { size = [300.0, 300.0], cells = [6, 6], corner = [0.0, 0.0], shape = "linear", base_elevation = 20.0, right_to_left_amplitude = 5.0 }

[mesh]
engine = "regular"
cell_size = "50 m"

[model]
thickness = "20 m"
K = "1e-4 m/s"
Sy = 0.12
recharge = "0.8 mm/day"
drain = true

[solver]
name = "modflow6"
"""


def write_project(scratch: Path, text: str = PROJECT) -> Path:
    path = scratch / "project.toml"
    path.write_text(text, encoding="utf-8")
    return path


def write_sites(scratch: Path, k: dict[str, str]) -> Path:
    path = scratch / "sites.csv"
    pd.DataFrame(
        {
            "site": list(k),
            "geology": ["granite" if i % 2 == 0 else "schist" for i in range(len(k))],
            "model.K": list(k.values()),
        }
    ).to_csv(path, index=False)
    return path


def make_case(site, call):
    """A case that writes a run folder by hand, for the fast second campaign."""
    from tests.unit.run_folders import make_run

    return make_run(Path(call.root), name=str(site["site"]))


def project_with_sites(scratch: Path, sites: dict) -> object:
    """The project with a `[sites]` section."""
    return load(write_project(scratch), set={f"sites.{key}": sites[key] for key in sites})


def test_three_synthetic_catchments_end_to_end_then_resume(scratch):
    project = write_project(scratch)
    sites_path = write_sites(scratch, {"a": "1e-4 m/s", "b": "2e-4 m/s", "c": "0 m/s"})
    call = Call.local(scratch)

    seen: list[dict] = []
    result = run(read(sites_path), project, call, parallel=3, name="camp", on_case=seen.append)

    assert len(result) == 3
    by_site = result.set_index("site")
    assert by_site.loc["a", "status"] == "completed"
    assert by_site.loc["b", "status"] == "completed"
    assert by_site.loc["c", "status"] == "failed"  # a failure is a row, not an exception
    assert "outside [1e-14, 100.0]" in by_site.loc["c", "error"]
    assert list(by_site["run"]) == ["a", "b", "c"]
    assert by_site.loc["a", "label"] is not None
    assert by_site.loc["a", "catchment_area"] == pytest.approx(90_000.0)  # the 300 m square
    assert by_site.loc["a", "geometry"].geom_type == "Polygon"
    assert by_site.loc["a", "model.K"] == pytest.approx(1e-4)  # the parameters table
    assert by_site.loc["a", "seconds"] > 0.5
    assert "geology" in result.columns  # the covariates are carried along
    assert (scratch / "campaigns" / "camp.parquet").is_file()
    assert (scratch / "campaigns" / "camp.gpkg").is_file()
    assert open(scratch / "runs" / "a").status == "completed"
    assert sorted(r["run"] for r in seen) == ["a", "b", "c"]

    # a second call resumes: the done cases cost milliseconds, only the failed one is played
    seen.clear()
    again = run(read(sites_path), project, call, parallel=3, name="camp", on_case=seen.append)
    assert [r["run"] for r in seen] == ["c"]
    assert list(again["status"]) == ["completed", "completed", "failed"]
    assert not (scratch / "runs" / "a_v2").exists()  # a done case is not played again

    # change the failing site: only this one is played again, and it completes now
    fixed = write_sites(scratch, {"a": "1e-4 m/s", "b": "2e-4 m/s", "c": "1.5e-4 m/s"})
    seen.clear()
    third = run(read(fixed), project, call, parallel=3, name="camp", on_case=seen.append)
    assert [r["run"] for r in seen] == ["c"]
    assert list(third["status"]) == ["completed", "completed", "completed"]
    # the first attempt of c failed before claiming a folder, so the fixed one takes `c`
    assert open(scratch / "runs" / "c").status == "completed"
    assert not (scratch / "runs" / "a_v2").exists() and not (scratch / "runs" / "b_v2").exists()

    # change a completed site: only this one is played again, under a new version
    changed = write_sites(scratch, {"a": "1e-4 m/s", "b": "3e-4 m/s", "c": "1.5e-4 m/s"})
    seen.clear()
    fourth = run(read(changed), project, call, parallel=3, name="camp", on_case=seen.append)
    assert [r["run"] for r in seen] == ["b_v2"]
    assert (scratch / "runs" / "b_v2").is_dir()
    assert fourth.set_index("site").loc["b", "model.K"] == pytest.approx(3e-4)
    assert not (scratch / "runs" / "a_v3").exists()


def test_the_result_table_feeds_a_second_campaign_and_the_geopackage_opens(scratch):
    project = write_project(scratch)
    sites_path = write_sites(scratch, {"a": "1e-4 m/s", "b": "2e-4 m/s", "c": "1.5e-4 m/s"})
    call = Call.local(scratch)
    first = run(read(sites_path), project, call, parallel=3, name="camp")
    assert (first["status"] == "completed").all()

    # the result table is the sites table of the next campaign: its model.K column binds
    results = read(scratch / "campaigns" / "camp.parquet")
    assert set(results["site"]) == {"a", "b", "c"}
    assert results.geometry.iloc[0].geom_type == "Polygon"
    assert results["model.K"].tolist() == ["0.0001 m/s", "0.0002 m/s", "0.00015 m/s"]

    second = run(results, make_case, call, parallel=3, name="second")
    assert (second["status"] == "completed").all()
    assert second["geometry"].geom_type.tolist() == ["Polygon"] * 3  # kept from the first campaign
    assert (scratch / "campaigns" / "second.parquet").is_file()

    # the GeoPackage opens in geopandas, with the polygons and the CRS
    opened = gpd.read_file(scratch / "campaigns" / "second.gpkg")
    assert len(opened) == 3
    assert opened.crs is not None
    assert opened.geometry.iloc[0].geom_type == "Polygon"
    assert opened["model.K"].tolist() == results["model.K"].tolist()


def test_a_project_with_a_sites_section_plays_its_cases(scratch):
    write_project(scratch)
    write_sites(scratch, {"a": ""})  # the row sets no K: the cases do
    project = project_with_sites(
        scratch,
        {
            "table": "sites.csv",
            "parallel": 2,
            "cases": {
                "low": {"base": ["project.toml"], "set": {"model.K": "5e-5 m/s"}},
                "high": {"base": ["project.toml"], "set": {"model.K": "5e-4 m/s"}},
            },
        },
    )
    project.figures.report = True
    result = run_project(project, Call.local(scratch))
    assert list(result["run"]) == ["a-low", "a-high"]  # <site>-<case>
    assert (scratch / "campaigns" / "campaign" / "report.html").is_file()
    assert (result["status"] == "completed").all()
    assert result.set_index("run").loc["a-low", "model.K"] == pytest.approx(5e-5)
    table = scratch / "campaigns" / "campaign.parquet"
    assert table.is_file()  # named after [run]
    page = report(str(table), str(scratch / "report.html"))["report"]
    text = Path(page).read_text(encoding="utf-8")
    assert text.count("<img") >= 2 and "not drawn" not in text  # model.K is not the same everywhere


def test_a_project_with_a_design_samples_its_parameters(scratch):
    write_project(scratch)
    write_sites(scratch, {"a": ""})  # the row sets no K: the design samples it
    project = project_with_sites(
        scratch,
        {
            "table": "sites.csv",
            "design": {
                "n": 2,
                "method": "lhs",
                "seed": 3,
                "parameters": {"model.K": {"bounds": ["1e-5 m/s", "1e-3 m/s"], "log": True}},
            },
        },
    )
    result = run_project(project, Call.local(scratch))
    assert list(result["run"]) == ["a-d0", "a-d1"]
    assert (result["status"] == "completed").all()
    ks = sorted(result["model.K"])
    assert 1e-5 <= ks[0] < ks[1] <= 1e-3  # two points in the bounds, the log design spreads them


def test_the_windows_of_sites_score_each_run_again_without_solving(scratch):
    days = pd.date_range("2001-01-01", "2001-12-31")
    gauge = pd.Series(0.002 + 0.001 * np.sin(days.dayofyear / 58), days)
    loaded = write_record(scratch, "discharge", "m3/s", {"Q": (150, 150, gauge)})
    text = PROJECT.replace(
        'name = "campaign"',
        'name = "campaign"\nstart = 2001-01-01\nend = 2001-12-31\nstep = "1 month"',
    )
    write_project(scratch, text)
    write_sites(scratch, {"a": "1e-4 m/s"})
    keys = read_assignments([loaded, 'sites.table="sites.csv"'])
    call = Call.local(scratch)
    plain = run_project(load(scratch / "project.toml", set=keys), call)
    assert not [name for name in plain.columns if name.endswith("_summer")]

    windows = [{"name": "summer", "months": [6, 7, 8, 9], "metrics": ["nse", "kge", "rmse"]}]
    project = load(scratch / "project.toml", set=keys | {"sites.windows": windows})
    scored = run_project(project, call)
    assert not (scratch / "runs" / "a_v2").exists()  # the sealed run is read again
    done = open(scratch / "runs" / "a")
    assert scored.loc[0, "discharge_nse_summer"] == pytest.approx(
        done.score("discharge", "nse", "Q", months=[6, 7, 8, 9])
    )
    assert np.isfinite(
        scored.loc[0, ["discharge_kge_summer", "discharge_rmse_summer"]].astype(float)
    ).all()
    assert "discharge_nse_summer" in pd.read_parquet(scratch / "campaigns" / "campaign.parquet")

    late = [{"name": "later", "start": "2005-01-01"}]
    project = load(scratch / "project.toml", set=keys | {"sites.windows": late})
    with pytest.raises(ConfigError, match="E101.*the window later has no day in the run a"):
        run_project(project, call)


def test_the_slurm_array_plays_one_case_per_task_and_collects_the_table(scratch):
    from hydromodpy.campaign import cluster

    write_project(scratch)
    write_sites(scratch, {"a": "", "b": ""})
    project = project_with_sites(
        scratch,
        {
            "table": "sites.csv",
            "cases": {"low": {"base": ["project.toml"], "set": {"model.K": "5e-5 m/s"}}},
            "slurm": {"time": "00:30:00", "partition": "fast", "cpus": 2, "memory": "8 GB"},
        },
    )
    text = cluster.script(project)
    for asked in ("time=00:30:00", "partition=fast", "cpus-per-task=2", "mem=8GB"):
        assert f"#SBATCH --{asked}\n" in text
    assert "#SBATCH --array=0-1" in text  # one task per case: a-low, b-low
    assert 'hmp run project.toml --case "$SLURM_ARRAY_TASK_ID"' in text
    assert (scratch / "campaign.slurm").read_text(encoding="utf-8") == text

    call = Call.local(scratch)
    record = cluster.one(project, 1, call)  # the task of case 1: b-low
    assert record["run"] == "b-low" and record["status"] == "completed"
    cluster.one(project, 0, call)
    table = cluster.collect(project)
    assert list(table["run"]) == ["a-low", "b-low"]
    assert (table["status"] == "completed").all()
    assert (scratch / "campaigns" / "campaign.gpkg").is_file()
    with pytest.raises(UsageError):
        cluster.one(project, 5, call)


SCRIPT = """\
import sys
import numpy  # a script imports numpy first, the case still gets one thread
from hydromodpy import campaign

def case(site, call):
    import os
    print("threads", os.environ["OPENBLAS_NUM_THREADS"], flush=True)

if __name__ == "__main__":
    table = campaign.run("sites.csv", case, parallel=1)
    print(list(table["status"]))
"""


def test_a_case_written_in_a_script_is_loaded_by_its_process(scratch):
    write_sites(scratch, {"a": ""})
    script = scratch / "study.py"
    script.write_text(SCRIPT, encoding="utf-8")
    done = subprocess.run(
        [sys.executable, str(script)], cwd=scratch, capture_output=True, text=True
    )
    assert done.stdout.splitlines() == ["['skipped']"], done.stderr
    # what a case prints goes to its own file: cases that run together would mix on the screen
    (words,) = scratch.glob(".hmp/campaign/*/a.log")
    assert "threads 1" in words.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(
    ("printed", "last"),
    [
        ("2026-12-23T14:30:14Z solve       26 of 36 periods\n", "solve       26 of 36 periods"),
        ("Traceback\nMemoryError: no room for 12 GB\n", "MemoryError: no room for 12 GB"),
        ("", ""),
    ],
)
def test_the_last_word_of_a_case_is_whole(scratch, printed, last):
    job = SimpleNamespace(record=scratch / "a.json")
    words_of(job).write_text(printed, encoding="utf-8")
    assert last_word(job) == last


def test_a_script_without_a_guard_does_not_start_campaigns_in_campaigns(scratch):
    write_sites(scratch, {"a": ""})
    script = scratch / "study.py"
    script.write_text(SCRIPT.replace('if __name__ == "__main__":', "if True:"))
    done = subprocess.run(
        [sys.executable, str(script)], cwd=scratch, capture_output=True, text=True
    )
    assert "['failed']" in done.stdout
    record = json.loads((scratch / ".hmp" / "campaign" / "campaign" / "a.json").read_text())
    assert '__name__ == "__main__"' in record["error"]


def test_a_campaign_stopped_by_its_flag_closes_its_runs_and_resumes(scratch):
    project = write_project(scratch)
    sites = read(write_sites(scratch, {"a": "1e-4 m/s", "b": "2e-4 m/s"}))
    flag = scratch / "stop.json"
    call = replace(Call.local(scratch), stop_flag=flag)

    def stop(record: dict) -> None:
        flag.write_text("{}")

    with pytest.raises(KeyboardInterrupt):
        run(sites, project, call, parallel=1, on_case=stop)
    table = gpd.read_parquet(scratch / "campaigns" / "campaign.parquet")
    assert list(table["status"]) == ["completed", "pending"]
    assert all(open(p).status != "running" for p in (scratch / "runs").iterdir())
    table = run(sites, project, Call.local(scratch), parallel=1)
    assert list(table["status"]) == ["completed", "completed"]


def test_the_verb_plays_the_sites_and_says_which_case_failed(scratch, capsys):
    path = write_project(scratch, PROJECT + '\n[sites]\ntable = "sites.csv"\nparallel = 2\n')
    write_sites(scratch, {"a": "1e-4 m/s", "b": "2e-4 m/s"})
    assert main(["run", str(path), "-o", "json"]) == 0
    assert [row["run"] for row in json.loads(capsys.readouterr().out)] == ["a", "b"]
    write_sites(scratch, {"a": "1e-4 m/s", "b": "0 m/s"})
    assert main(["run", str(path)]) == 23
    assert "1 of 2 cases failed (b)" in capsys.readouterr().err
    assert main(["run", str(path), "--case", "1"]) == 23
    assert main(["run", str(path), "--case", "0", "-q"]) == 0


def dated(scratch: Path, sites: str, text: str = "") -> Path:
    """A project with dates, its `[sites]` and the text of its table."""
    (scratch / "sites.csv").write_text(sites)
    return small_file(scratch, TEXT + f'\n[sites]\ntable = "sites.csv"\n{text}')


def write_map(path: Path, value: float) -> None:
    profile = {"driver": "GTiff", "width": 1, "height": 1, "count": 1, "dtype": "float32"}
    place = {"crs": "EPSG:2154", "transform": Affine(2000, 0, -500, 0, -2000, 1500)}
    with rasterio.open(path, "w", **profile, **place) as out:
        out.write(np.full((1, 1, 1), value, "float32"))


def test_a_map_of_each_site_is_a_part_of_its_case(scratch):
    file = dated(scratch, "site,data.maps.t\na-1,t.tif\nb,u.tif\n")
    file.write_text(file.read_text().replace('thickness = "30 m"', 'thickness = { map = "t" }'))
    write_map(scratch / "t.tif", 30.0)
    write_map(scratch / "u.tif", 40.0)
    first = run_project(load(file))
    assert first["status"].tolist() == ["completed", "completed"], first["error"].tolist()
    write_map(scratch / "t.tif", 80.0)
    again = run_project(load(file))
    assert again["seconds"][0] != first["seconds"][0] and again["seconds"][1] == first["seconds"][1]


def test_a_frozen_campaign_wants_its_lockfile(scratch):
    file = dated(scratch, "site,data.maps.t\na,t.tif\n")
    file.write_text(file.read_text().replace('thickness = "30 m"', 'thickness = { map = "t" }'))
    write_map(scratch / "t.tif", 30.0)
    call = replace(Call.local(scratch), lock=scratch / "hydromodpy.lock")
    assert "lockfile" in run_project(load(file), call)["error"][0]


def test_collect_leaves_out_the_results_of_an_older_project(scratch):
    file = dated(scratch, "site,model.K\na,1e-4\n")
    cluster.one(load(file), 0)
    assert cluster.collect(load(file))["status"].tolist() == ["completed"]
    assert cluster.collect(load(file, set={"model.Sy": 0.2}))["status"].tolist() == ["pending"]


def test_the_slurm_script_reads_the_project_as_it_was_given(scratch, capsys):
    file = dated(scratch, "site,model.K\na,1e-4\n")
    assert main(["run", str(file), "--slurm", "--set", "study.title='a b'"]) == 0
    line = (scratch / "campaign.slurm").read_text().splitlines()[-1]
    assert "study.title=" in line and shlex.split(line)[4:5] == ["study.title='a b'"]
    asked = ["run", str(file), "--slurm", "--set", "sites.slurm.cpus=4"]
    asked += ["--data-root", str(scratch / "in")]
    assert main(asked) == 0
    text = (scratch / "campaign.slurm").read_text()
    assert "--cpus-per-task=4" in text and f"--data-root {scratch / 'in'}" in text


@pytest.mark.parametrize(
    ("sites", "text", "says"),
    [
        ("site\na-b\na\n", "cases = { c = {}, b-c = {} }", "both named a-b-c"),
        ("site,model.K\na,1e-4\n", 'cases = { c = { set = { "model.K" = 1e-6 } } }', "both write"),
        (
            "site,model.K\na,1e-4\n",
            'design = { n = 2, parameters = { "model.K" = { bounds = [1e-6, 1e-4] } } }',
            "both write",
        ),
        ("site\na\n", 'bind = { kkk = "model.K" }', "kkk, no such column"),
        ("site,model.K\na,-1\nb,-1\n", "", "model"),
    ],
)
def test_a_campaign_that_cannot_start(scratch, sites, text, says):
    with pytest.raises(ConfigError, match=says):
        run_project(load(dated(scratch, sites, text)))


def test_two_cases_with_one_solution_share_their_run(scratch):
    done = run_project(load(dated(scratch, "site\na\n", "cases = { b = {}, c = {} }")))
    assert done["status"].tolist() == ["completed"] * 2, done["error"].tolist()
    assert done["run"].nunique() == 1


def test_a_case_that_is_stopped_leaves_its_record(scratch, monkeypatch):
    def stopped(project, call, **_):
        raise KeyboardInterrupt("someone asked")

    monkeypatch.setattr("hydromodpy.pipeline.run.run", stopped)
    record = cluster.one(load(dated(scratch, "site\na\n")), 0)
    assert (record["status"], record["error"]) == ("stopped", "KeyboardInterrupt: someone asked")


def test_a_figure_that_fails_leaves_its_cases_complete(scratch):
    figures = '[figures]\non_error = "raise"\n[figures.draw.too_early]\nfigure = "map"\ntime = "1990-01-01"\n'
    write_project(scratch, PROJECT + '\n[sites]\ntable = "sites.csv"\n' + figures)
    write_sites(scratch, {"a": "1e-5 m/s"})
    with pytest.raises(DisplayError, match="a figure of 1 cases is not drawn, first a: "):
        run_project(load(scratch / "project.toml"), Call.local(scratch))
    (row,) = read_results(scratch / "campaigns" / "campaign.parquet").to_dict("records")
    assert row["status"] == "completed" and row["catchment_area"] > 0
    assert "too_early is not drawn" in row["error"]


def test_a_case_without_one_of_its_data_says_so_and_is_played_again(scratch):
    """The three services were down, and the campaign showed five completed catchments."""
    lost = """
[data.geology]
sources = [{ source = "file", path = "zones.gpkg", code_column = "zone" }]
"""
    text = PROJECT.replace("[run]\n", '[run]\nmode = "prepare"\nuntil = "data"\n') + lost
    project = write_project(scratch, text)
    sites = read(write_sites(scratch, {"a": "1e-4 m/s"}))
    call, seen = Call.local(scratch), []
    with pytest.warns(UserWarning, match="a has no geology: .*zones.gpkg"):
        result = run(sites, project, call, name="camp", on_case=seen.append)
    assert (result["status"].item(), result["missing"].item()) == ("completed", "geology")
    zones = gpd.GeoDataFrame({"zone": ["g"]}, geometry=[box(0, 0, 300, 300)], crs="EPSG:2154")
    zones.to_file(scratch / "zones.gpkg")
    again = run(sites, project, call, name="camp", on_case=seen.append)
    assert len(seen) == 2 and "missing" not in again.columns
    run(sites, project, call, name="camp", on_case=seen.append)
    assert len(seen) == 2  # nothing is missing any more, so nothing is played
