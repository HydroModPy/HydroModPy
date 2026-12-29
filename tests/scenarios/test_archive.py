"""An archive is a project that stands alone, and a folder of archives is a base.

One project is played once: a run, a run that starts from it, a calibration, a script beside them,
a record inside the folder and one outside of it, read through a base file that is outside too. It is
archived, unfolded somewhere else, read, checked and played again there.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from hydromodpy.api import verbs
from hydromodpy.calibration.journal import open_session
from hydromodpy.config.load import load
from hydromodpy.errors import StoreError, UsageError
from hydromodpy.fields import FIELDS
from hydromodpy.io import sha256_file
from hydromodpy.pipeline.publish import _Places, publish
from hydromodpy.pipeline.replay import replay
from hydromodpy.pipeline.run import run
from hydromodpy.runs import catalog
from hydromodpy.runs.archive import CARD, CRATE, FILES, read_archive, row_of, verify
from hydromodpy.runs.run import Run
from hydromodpy.runs.run import open as open_run
from tests.small_project import TEXT, small_file, write_record

FROZEN = Path(__file__).parents[1] / "frozen"
DAYS = pd.date_range("2001-01-01", "2001-12-31")
STUDY = """
[study]
title = "Two runs and a search"
creators = ["Riviere, Ada"]
license = "CC-BY-4.0"
input_licenses = { "*" = "etalab-2.0", "../shared/private*" = "LicenseRef-private" }
attached = ["read_*.py"]
"""
SEARCH = """base = "project.toml"
[run]
mode = "calibration"
[calibration]
name = "cal"
method = { name = "grid", points = 3 }
max_trials = 3
uncertainty = false
[calibration.parameters.K]
bounds = ["1e-6 m/s", "1e-3 m/s"]
scale = "log"
[calibration.targets.q]
observed = "data.discharge"
metric = "rmse"
"""


def record(folder: Path, kind: str, unit: str, value: float) -> None:
    write_record(folder, kind, unit, {"S1": (500.0, 500.0, pd.Series(value, DAYS))})


@pytest.fixture(scope="module")
def played(tmp_path_factory) -> Path:
    """The folder of the project, once everything in it was played."""
    from hydromodpy.pipeline.calibrate import calibrate

    top = tmp_path_factory.mktemp("archive")
    root = top / "project"
    small_file(root, 'base = "../common/base.toml"\n' + TEXT.split("[model.recharge]")[0] + STUDY)
    (top / "common").mkdir()
    (top / "common" / "base.toml").write_text(
        '[[data.recharge.sources]]\nsource = "file"\npath = "../shared/recharge"\nunit = "mm/day"\n'
    )
    record(top / "shared", "recharge", "mm/day", 1.0)
    record(root, "discharge", "m3/s", 0.01)
    with (root / "project.toml").open("a") as file:
        file.write(
            '\n[[data.discharge.sources]]\nsource = "file"\npath = "discharge"\nunit = "m3/s"\n'
        )
    (root / "read_it.py").write_text("half = 1 / 2  # nothing of the machine\n")
    run(load(root / "project.toml"))
    run(load(root / "project.toml", set={"run.name": "after", "model.initial": {"run": "small"}}))
    (root / "search.toml").write_text(SEARCH)
    calibrate(load(root / "search.toml"))
    return root


@pytest.fixture(scope="module")
def unfolded(played, tmp_path_factory) -> Path:
    """The archive of the project, unfolded in another place."""
    away = tmp_path_factory.mktemp("away")
    path = publish(played / "project.toml", away / "one.zip")
    with zipfile.ZipFile(path) as file:
        assert file.namelist()[0] == f"one/{CARD}", "a reader finds the card at once"
        file.extractall(away)
    return away / "one"


def test_the_archive_of_a_project_is_whole_and_open(unfolded):
    assert verify(unfolded) == [] == verify(unfolded.parent / "one.zip")
    card = read_archive(unfolded)
    assert card == read_archive(unfolded.parent / "one.zip")
    assert card["open"] and card["whole"], (card["closed_because"], card["missing"])
    assert {row["name"] for row in card["runs"]} == {"small", "after", "cal"}
    assert [row["name"] for row in card["sessions"]] == ["cal"]
    assert (unfolded / "read_it.py").is_file()
    assert {row["path"] for row in card["inputs"]} == {
        f"{folder}/{kind}_file_{one}.csv"
        for folder, kind in (("discharge", "discharge"), ("inputs/recharge", "recharge"))
        for one in ("S1", "LOC")
    }
    assert {row["license"] for row in card["inputs"]} == {"etalab-2.0"}


def test_the_archive_opens_as_a_project_and_every_run_plays_again(unfolded, played, tmp_path):
    away = shutil.copytree(unfolded, tmp_path / "elsewhere")
    project = load(away / "project.toml")
    assert project.root == away
    first = load(played / "project.toml")
    assert project.model == first.model and project.run == first.run
    for name in ("small", "after"):
        _, gaps = replay(open_run(away / "runs" / name))
        assert max(gaps.values()) == 0.0, name
    found = open_session(away / "sessions" / "cal")
    assert found.values == open_session(played / "sessions" / "cal").values
    assert len(found.trials()) == 3 and len(found.series(1))
    assert load(away / "sessions" / "cal" / "found" / "all.toml").root == away


def test_a_run_keeps_its_id_and_the_row_its_first_seal(unfolded, played):
    rows = {row["name"]: row for row in read_archive(unfolded)["runs"]}
    for name, row in rows.items():
        first = open_run(played / "runs" / name)
        assert row["run_id"] == first.run_id
        assert row["sealed_as"] == sha256_file(first.path / "manifest.json")
        assert row["seal"] == sha256_file(unfolded / "runs" / name / "manifest.json")
        assert row["seal"] != row["sealed_as"], "a path out of the project was rewritten"
    assert rows["after"]["parents"] == [rows["small"]["run_id"]]
    assert rows["cal"]["session"] == "cal" and rows["cal"]["label"] == "calibrated"


def test_a_run_that_names_nothing_outside_is_copied_to_the_byte(tmp_path):
    done = run(load(small_file(tmp_path / "project")))
    card = read_archive(publish(done, tmp_path / "copy"))
    (row,) = card["runs"]
    assert row["seal"] == row["sealed_as"]
    # the project of the archive finds its run and solves nothing
    shutil.copyfile(tmp_path / "project" / "project.toml", tmp_path / "copy" / "project.toml")
    again = run(load(tmp_path / "copy" / "project.toml"))
    assert again.path == tmp_path / "copy" / "runs" / "small" and again.run_id == done.run_id


def test_a_row_says_what_a_run_is_without_opening_it(unfolded):
    row = next(r for r in read_archive(unfolded)["runs"] if r["name"] == "small")
    assert (row["start"], row["end"], row["steps"]) == ("2001-01-01", "2002-01-01", 12)
    assert row["solver"] == "modflow6" and row["cells"] == 100 and row["area_m2"] == 1e6
    assert row["bbox"] is None, "a synthetic site is nowhere"
    values = {p["param_name"]: (p["value"], p["unit"]) for p in row["parameters"]}
    assert values["K"] == (1e-4, "m s-1") and values["Sy"] == (0.05, "1")
    assert row["options_recorded"]
    options = open_run(unfolded / row["path"]).provenance()["options"]
    assert options["solver"]["name"] == "modflow6", "a default nobody wrote is there"


def test_the_dictionary_says_each_name_of_the_archive(unfolded):
    known = json.loads((unfolded / "dictionary.json").read_text(encoding="utf-8"))
    done = open_run(unfolded / "runs" / "small")
    assert known["fields"]["head"]["unit"] == "m"
    stored = {p.name for p in (done.path / "fields.zarr").iterdir()} & {*FIELDS}
    assert stored == {*known["fields"]}
    for name, columns in known["tables"].items():
        if name in done.tables():
            assert {*done.table(name).columns} <= {*columns}, name
    assert known["options"]["model.thickness.value"]["meaning"]
    assert all(one["meaning"] for one in known["options"].values())


def test_a_calibration_leaves_the_machine_and_its_working_files_behind(unfolded, played):
    session = unfolded / "sessions" / "cal"
    document = json.loads((session / "session.json").read_text(encoding="utf-8"))
    assert not {"host", "pid"} & {*document}
    assert list((played / "sessions" / "cal").rglob("*.pkl")), "the test looks at the right place"
    assert not list(unfolded.rglob("*.pkl")) and not (session / ".hmp").exists()
    (row,) = read_archive(unfolded)["sessions"]
    assert row["session_id"] == document["session_id"] and len(row["session_id"]) == 36
    assert row["trials"] == 3 and row["found"][0]["key"] == "model.K"
    kept = open_run(unfolded / "runs" / "cal").run_id
    assert row["runs"] == [kept]


def test_the_same_content_has_the_same_id(unfolded, played, tmp_path):
    card = read_archive(unfolded)
    again = read_archive(publish(played / "project.toml", tmp_path / "again"))
    assert again["id"] == card["id"] == sha256_file(unfolded / FILES)
    if shutil.which("sha256sum") is None:
        pytest.skip("this machine has no sha256sum")
    done = subprocess.run(["sha256sum", "-c", "--quiet", FILES], cwd=unfolded, capture_output=True)
    assert done.returncode == 0, "the list is checked without HydroModPy"
    less = read_archive(publish(played / "runs" / "small", tmp_path / "less"))
    assert less["id"] != card["id"]


def test_a_run_brings_the_run_it_starts_from(played, tmp_path):
    card = read_archive(publish(played / "runs" / "after", tmp_path / "copy"))
    assert [row["name"] for row in card["runs"]] == ["small", "after"]
    assert verify(tmp_path / "copy") == []
    shutil.copytree(played / "runs", tmp_path / "alone" / "runs")
    shutil.rmtree(tmp_path / "alone" / "runs" / "small")
    card = read_archive(publish(tmp_path / "alone" / "runs" / "after", tmp_path / "lost"))
    assert not card["whole"] and "after starts from the run small, which is gone" in card["missing"]


def test_a_run_brings_the_run_that_drew_its_mesh(played, tmp_path):
    zone = {"run": "small", "field": "water_table_depth", "below": "100 m", "cell_size": "100 m"}
    mesh = {"mesh.engine": "voronoi", "mesh.cell_size": "300 m", "mesh.zones": [zone]}
    fine = run(load(played / "project.toml", set={"run.name": "fine"} | mesh))
    try:
        out = publish(fine, tmp_path / "copy")
    finally:
        shutil.rmtree(fine.path)
    assert [row["name"] for row in read_archive(out)["runs"]] == ["small", "fine"]
    assert verify(out) == []
    _, gaps = replay(open_run(out / "runs" / "fine"))
    assert max(gaps.values()) == 0.0


def with_study(played: Path, folder: Path, study: str) -> Path:
    """The same project with another [study], its runs beside it."""
    shutil.copytree(played.parent, folder, ignore=shutil.ignore_patterns("sessions", ".hmp"))
    file = folder / "project" / "project.toml"
    file.write_text(file.read_text().replace(STUDY, study))
    return file


def test_a_file_of_the_user_needs_a_licence_and_a_private_copy_says_so(played, tmp_path):
    file = with_study(played, tmp_path / "a", "\n")
    card = read_archive(publish(file, tmp_path / "shared"))
    assert not card["open"] and not card["whole"]
    assert not any(row["here"] for row in card["inputs"])
    assert "Inputs left out" in (tmp_path / "shared" / "README.md").read_text()
    assert verify(tmp_path / "shared") == [], "what is left out is said, so it is no problem"

    card = read_archive(publish(file, tmp_path / "mine", all_inputs=True))
    assert card["whole"] and all(row["here"] for row in card["inputs"])
    assert not card["open"] and any("no licence" in why for why in card["closed_because"])
    assert "Not to be shared as it is" in (tmp_path / "mine" / "README.md").read_text()


def test_the_last_pattern_that_names_a_file_gives_its_licence(played, tmp_path):
    study = STUDY.replace("../shared/private*", "../shared/recharge/*")
    card = read_archive(publish(with_study(played, tmp_path / "a", study), tmp_path / "out"))
    licences = {row["path"].split("/")[0]: (row["license"], row["here"]) for row in card["inputs"]}
    assert licences == {
        "discharge": ("etalab-2.0", True),
        "inputs": ("LicenseRef-private", False),
    }


def test_an_input_that_changed_since_the_run_is_not_given_for_the_one_it_read(played, tmp_path):
    file = with_study(played, tmp_path / "a", STUDY)
    record(file.parent, "discharge", "m3/s", 0.02)
    card = read_archive(publish(file, tmp_path / "out"))
    assert not card["whole"]
    assert "discharge_file_S1.csv changed since the run" in card["missing"]


def test_a_copy_beside_its_original_gives_each_file_once(played, tmp_path):
    file = with_study(played, tmp_path / "a", STUDY)
    card = read_archive(publish([file, file.parent / "runs" / "small"], tmp_path / "out"))
    assert card["open"] and card["whole"]
    names = [row["name"] for row in card["inputs"]]
    assert len(names) == len({*names}) and "inputs/recharge_2" not in str(card["inputs"])


def test_a_project_that_moved_with_its_data_is_archived_whole(tmp_path):
    top = tmp_path / "first"
    text = TEXT.split("[model.recharge]")[0] + STUDY.replace('attached = ["read_*.py"]', "")
    text += '[[data.recharge.sources]]\nsource="file"\npath="../shared/recharge"\nunit="mm/day"\n'
    record(top / "shared", "recharge", "mm/day", 1.0)
    run(load(small_file(top / "project", text)))
    top.rename(tmp_path / "second")
    out = publish(tmp_path / "second" / "project" / "project.toml", tmp_path / "out")
    card = read_archive(out)
    assert card["whole"], card["missing"]
    assert verify(out) == []
    shutil.rmtree(tmp_path / "second")
    _, gaps = replay(open_run(out / "runs" / "small"))
    assert max(gaps.values()) == 0.0


def test_an_archive_without_its_fields_keeps_what_a_base_asks(played, tmp_path):
    whole = publish(played / "runs" / "small", tmp_path / "whole")
    light = publish(played / "runs" / "small", tmp_path / "light", fields=False)
    assert verify(light) == []
    (row,) = read_archive(light)["runs"]
    assert "fields.zarr/head" in row["purged"] and row["steps"] == 12
    kept, full = (open_run(p / "runs" / "small") for p in (light, whole))
    pd.testing.assert_frame_equal(kept.table("budgets"), full.table("budgets"))
    np.testing.assert_array_equal(kept.field("ground_altitude"), full.field("ground_altitude"))
    again, _ = replay(kept)
    np.testing.assert_array_equal(again.field("head"), full.field("head"))


def test_a_folder_of_archives_is_a_base(unfolded, played, tmp_path):
    import duckdb

    base = tmp_path / "base"
    shutil.copytree(unfolded, base / "one")
    publish(played / "runs" / "small", base / "brittany" / "two")
    assert len(catalog.projects_of(base)) == 2
    assert len(catalog.find(base)) == 4
    runs = catalog.query(base, "SELECT run_id, avg(value) AS k FROM parameters GROUP BY ALL")
    assert len(runs) == 3, "a run held by two archives counts once"
    listed = verbs.status([str(base)])
    assert {*listed["project"]} == {"one", "two"}
    # and without HydroModPy
    found = duckdb.sql(
        f"""SELECT DISTINCT r.run_id, p.value AS k
        FROM read_json('{base}/**/{CARD}', union_by_name = true) a, unnest(a.runs) t(r),
             unnest(r.parameters) u(p)
        WHERE a.open AND p.param_name = 'K'"""
    ).fetchall()
    assert len(found) == 3 and (1e-4 in {k for _, k in found})


def test_a_run_of_before_still_has_its_row(tmp_path):
    with zipfile.ZipFile(FROZEN / "format_1.zip") as file:
        file.extractall(tmp_path / "runs")
    row = row_of(Run(tmp_path / "runs" / "small"))
    assert not row["options_recorded"] and row["steps"] == 12
    assert {p["param_name"] for p in row["parameters"]} >= {"K", "Sy"}


def test_the_verbs_write_and_check_an_archive(played, tmp_path):
    out = verbs.publish([str(played / "project.toml")], str(tmp_path / "p.tar"))
    assert out["published"].endswith("p.tar") and (out["runs"], out["sessions"]) == (3, 1)
    assert out["open"] and out["whole"] and "missing" not in out
    assert verbs.verify(out["published"])["intact"]
    assert [p.name for p in tmp_path.iterdir()] == ["p.tar"], "no working folder is left"


@pytest.mark.parametrize(
    ("said", "wanted"),
    [
        ("data/dem.tif", "data/dem.tif"),
        ("1e-4 m/s", "1e-4 m/s"),
        ("", ""),
        ("https://hubeau.eaufrance.fr/api", "https://hubeau.eaufrance.fr/api"),
        ("data:discharge", "data:discharge"),
        ("../shared/dem.tif", "inputs/shared/dem.tif"),
        ("../shared", "inputs/shared"),
        ("../shared/*.csv", "inputs/shared/*.csv"),
        ("../elsewhere/dem.tif", "../elsewhere/dem.tif"),
        ("{root}/data/dem.tif", "data/dem.tif"),
        ("{top}/shared/dem.tif", "inputs/shared/dem.tif"),
    ],
)
def test_only_a_path_out_of_the_project_is_rewritten(tmp_path, said, wanted):
    top = tmp_path.resolve()
    root = top / "project"
    places = _Places(root, {top / "shared": "inputs/shared"})
    said = said.format(top=top, root=root)
    assert places.word(said, root) == wanted
    assert places.toml(f'a = "{said}"  # {said}\n', root).startswith(f'a = "{wanted}"')


def test_a_base_file_that_moves_still_names_its_neighbours(tmp_path):
    top = tmp_path.resolve()
    places = _Places(
        top / "project", {top / "common": "inputs/common", top / "shared": "inputs/shared"}
    )
    text = 'dem = "../shared/dem.tif"\nunit = "m3/s"\nurl = "https://a.org//b"\nown = "k.csv"\n'
    assert places.toml(text, top / "common") == text, "the two folders keep their distance"
    assert places.toml('here = "../project/data/a.csv"', top / "common") == (
        'here = "../../data/a.csv"'
    )


# -- what must not leave, and what must be seen when it arrives --------------------------------


def one_licence(licence: str, *patterns: str) -> str:
    """[study] with an open licence for every file, and this one for the patterns."""
    private = "".join(f', "{one}" = "{licence}"' for one in patterns)
    return STUDY.replace(', "../shared/private*" = "LicenseRef-private"', private)


def test_a_private_file_does_not_leave_by_another_door(played, tmp_path):
    study = one_licence("LicenseRef-private", "discharge/*", "notes.txt")
    study = study.replace('"read_*.py"', '"read_*.py", "discharge/*.csv", "notes.txt"')
    file = with_study(played, tmp_path / "a", study)
    (file.parent / "notes.txt").write_text("not yet published\n")
    out = publish(file, tmp_path / "out")
    assert not (out / "discharge").exists() and not (out / "notes.txt").exists()
    card = read_archive(out)
    assert card["open"] and "notes.txt is left out" in card["missing"]
    # a private copy takes them, and says it is one
    card = read_archive(publish(file, tmp_path / "all", all_inputs=True))
    assert not card["open"] and (tmp_path / "all" / "notes.txt").is_file()


def test_a_licence_follows_the_links_of_the_project(played, tmp_path):
    file = with_study(played, tmp_path / "a", one_licence("LicenseRef-private", "discharge/*"))
    kept = file.parent / "discharge"
    kept.rename(tmp_path / "restricted")
    kept.symlink_to(tmp_path / "restricted")
    out = publish(file, tmp_path / "out")
    rows = [r for r in read_archive(out)["inputs"] if r["name"].startswith("discharge")]
    assert rows and all(r["license"] == "LicenseRef-private" and not r["here"] for r in rows)
    assert not list(out.rglob("discharge_file*"))


@pytest.mark.parametrize("licence", ["All rights reserved", "proprietary", "CC-BY 4.0 or so"])
def test_an_unknown_licence_opens_nothing(played, tmp_path, licence):
    card = read_archive(
        publish(
            with_study(played, tmp_path / "a", one_licence(licence, "discharge/*")), tmp_path / "o"
        )
    )
    assert not any(r["here"] for r in card["inputs"] if r["license"] == licence)
    study = STUDY.replace('license = "CC-BY-4.0"', f'license = "{licence}"')
    assert not read_archive(publish(with_study(played, tmp_path / "b", study), tmp_path / "p"))[
        "open"
    ]


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("read_a.py", "# https://a.org/x?key=abcd1234\n"),
        ("read_a.py", "url = 'ftp://ada:hunter22@a.org/x'\n"),
        ("read_a.py", "KEEP = {'client_secret': 'abcd'}\n"),
        ("read_a.py", "dem = '/mnt/disk/ada.martin/dem.tif'\n"),
        ("read_a.py", "dem = 'C:\\\\Users\\\\ada\\\\dem.tif'\n"),
        ("read_a.env", "API_TOKEN=abcd1234\n"),
        ("read_a.sh", "#!/bin/sh\nexport my_password=abcd\n"),
        ("read_a.txt", "r\xe9sum\xe9, password: abcd\n"),
    ],
)
def test_a_secret_or_a_path_stops_the_archive_whatever_the_file(played, tmp_path, name, text):
    file = with_study(played, tmp_path / "a", STUDY.replace("read_*.py", "read_*"))
    (file.parent / name).write_bytes(text.encode("latin-1"))
    with pytest.raises(StoreError, match=name):
        publish(file, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_a_script_that_asks_for_its_password_is_taken(played, tmp_path):
    file = with_study(played, tmp_path / "a", STUDY)
    text = "import os\npassword = os.environ['A']\ntoken = None\nhalf = 1/2\nlogo = 'https://a.org/media/a.png'\n"
    (file.parent / "read_a.py").write_text(text)
    assert read_archive(publish(file, tmp_path / "out"))["open"]


def test_the_table_of_a_campaign_leaves_without_the_paths_of_its_errors(played, tmp_path):
    file = with_study(played, tmp_path / "a", STUDY)
    (file.parent / "campaigns").mkdir()
    table = pd.DataFrame(
        {"site": ["a", "b"], "error": [None, "no file /home/ada/k.tif, ada@b.org"]}
    )
    table.to_parquet(file.parent / "campaigns" / "c.parquet")
    out = publish(file, tmp_path / "out")
    said = pd.read_parquet(out / "campaigns" / "c.parquet")
    assert said["error"][1] == "no file <absolute path> <e-mail>" and list(said) == list(table)
    assert "campaigns/c.parquet" in read_archive(out)["project"]
    table["note"] = "password=hunter22"
    table.to_parquet(file.parent / "campaigns" / "c.parquet")
    with pytest.raises(StoreError, match="c.parquet"):
        publish(file, tmp_path / "again")


def test_a_record_may_name_its_author_and_not_its_key(played, tmp_path):
    file = with_study(played, tmp_path / "a", STUDY)
    side = file.parent / "discharge" / "discharge_file_S1.csv.json"
    side.write_text(json.dumps({"by": "ada@b.org", "url": "https://a.org/x?sig=abcd1234"}))
    out = publish(file, tmp_path / "out")
    copied = (out / "discharge" / side.name).read_text()
    assert "ada@b.org" in copied and "abcd1234" not in copied


def test_the_name_of_the_user_is_no_folder_of_the_archive(tmp_path, monkeypatch):
    monkeypatch.setattr("getpass.getuser", lambda: "ada")
    record(tmp_path / "ada", "recharge", "mm/day", 1.0)
    (tmp_path / "ada" / "recharge").rename(tmp_path / "moved")
    (tmp_path / "ada").rmdir()
    (tmp_path / "moved").rename(tmp_path / "ada")
    text = TEXT.split("[model.recharge]")[0] + STUDY.replace('attached = ["read_*.py"]', "")
    text += '[[data.recharge.sources]]\nsource="file"\npath="../ada"\nunit="mm/day"\n'
    done = run(load(small_file(tmp_path / "project", text)))
    card = read_archive(publish(done, tmp_path / "out"))
    assert {r["path"].rpartition("/")[0] for r in card["inputs"]} == {"inputs/data"}


def test_two_base_files_of_one_name_have_two_places(tmp_path):
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "base.toml").write_text(
            f'[study]\n{"title" if name == "a" else "doi"} = "x"\n'
        )
    text = 'base = ["../a/base.toml", "../b/base.toml"]\n' + TEXT
    file = small_file(tmp_path / "project", text)
    run(load(file))
    card = read_archive(publish(file, tmp_path / "out"))
    assert {*card["project"]} == {"inputs/a/base.toml", "inputs/b/base.toml", "project.toml"}


def test_a_run_that_failed_is_taken_by_force_and_is_not_whole(played, tmp_path):
    file = with_study(played, tmp_path / "a", STUDY)
    failed = file.parent / "runs" / "after"
    outcome = json.loads((failed / "outcome.json").read_text())
    (failed / "outcome.json").write_text(json.dumps(outcome | {"status": "failed"}))
    (failed / "manifest.json").unlink()
    (failed / "provenance.json").unlink()  # it failed before it read its data
    assert "after" not in {r["name"] for r in read_archive(publish(file, tmp_path / "o"))["runs"]}
    out = publish(file, tmp_path / "forced", force=True)
    card = read_archive(out)
    assert not card["whole"] and any("after is failed" in why for why in card["missing"])
    assert verify(out) == []


def test_an_archive_is_not_written_among_the_runs_and_an_empty_folder_stays(played, tmp_path):
    file = with_study(played, tmp_path / "a", STUDY)
    for where in ("runs/new", "runs/small/figures", "sessions/x.zip"):
        with pytest.raises(UsageError, match="somewhere else"):
            publish(file, file.parent / where)
    (file.parent / "read_a.py").write_text("password = 'abcd'\n")
    (tmp_path / "out").mkdir()
    with pytest.raises(StoreError):
        publish(file, tmp_path / "out")
    assert not list((tmp_path / "out").iterdir())


def edited(folder: Path, change) -> None:
    card = json.loads((folder / CARD).read_text())
    change(card)
    (folder / CARD).write_text(json.dumps(card))


@pytest.mark.parametrize(
    ("damage", "said"),
    [
        (lambda a: (a / "evil.py").write_text("1"), "evil.py was added"),
        (lambda a: (a / "evil.pkl").write_text("1"), "evil.pkl may run code"),
        (lambda a: (a / "l").symlink_to("/etc/hostname"), "l is a link"),
        (lambda a: shutil.copytree(a / "runs/small", a / "runs/forged"), "runs/forged/"),
        (
            lambda a: edited(a, lambda c: c["runs"][0]["parameters"][0].update(value=9.0)),
            "another parameters",
        ),
        (lambda a: edited(a, lambda c: c["inputs"][0].update(license=None)), "open, but"),
        (lambda a: edited(a, lambda c: c["inputs"].clear()), "does not list its input"),
        (lambda a: edited(a, lambda c: c.pop("inputs")), "does not have the layout"),
        (lambda a: edited(a, lambda c: c.update(id="0" * 64)), "is not the one"),
        (lambda a: (a / FILES).unlink(), f"{FILES} is missing"),
        (lambda a: (a / CRATE).write_text("{}"), f"{CRATE} is not the one"),
        (lambda a: edited(a, lambda c: c["inputs"][0].update(here=False)), "whole, but"),
        (lambda a: edited(a, lambda c: c.update(runs=3)), "does not have the layout"),
        (lambda a: edited(a, lambda c: c["runs"].pop()), "was added"),
        (lambda a: (a / "runs/small/config.toml").write_text("= ="), "small:"),
    ],
    ids="script pickle link run parameter licence input key id list crate whole rows row toml".split(),
)
def test_verify_sees_what_was_done_to_an_archive(unfolded, tmp_path, damage, said):
    damaged = shutil.copytree(unfolded, tmp_path / "one")
    damage(damaged)
    problems = verify(damaged)
    assert any(said in one for one in problems), problems


def test_a_row_of_an_older_version_that_lacks_a_column_is_still_true(unfolded, tmp_path):
    old = shutil.copytree(unfolded, tmp_path / "one")
    edited(old, lambda c: [p.pop("zone_id") for r in c["runs"] for p in r["parameters"]])
    assert verify(old) == []


def test_a_file_with_two_cards_or_a_link_is_refused(unfolded, tmp_path):
    two = shutil.copy(unfolded.parent / "one.zip", tmp_path / "two.zip")
    with zipfile.ZipFile(two, "a") as file:
        file.writestr(f"e/{CARD}", (unfolded / CARD).read_text())
    for read in (read_archive, verify):
        with pytest.raises(StoreError, match="several"):
            read(two)
    linked = shutil.copytree(unfolded, tmp_path / "linked")
    (linked / "again").symlink_to("runs")
    with tarfile.open(tmp_path / "l.tar", "w") as file:
        file.add(linked, "one")
    with pytest.raises(StoreError, match="is a link"):
        verify(tmp_path / "l.tar")


def test_a_file_that_unfolds_to_more_than_the_disk_is_refused(unfolded, monkeypatch):
    monkeypatch.setattr("shutil.disk_usage", lambda _: SimpleNamespace(free=10))
    with pytest.raises(StoreError, match="more than"):
        verify(unfolded.parent / "one.zip")
