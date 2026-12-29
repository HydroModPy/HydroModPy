"""Four sites of a table, calibrated in one session, each with its own law of K.

The sites are four planes of 100 cells with a different slope each; a run of each one gives the
head it has at cell (0, 5, 8) under its own K, and that head is the observation of the site.
One module fixture builds the table and the four truth runs; each sharing mode is then a project
file on the same folder: one value per site (with its bounds in the `K_min`/`K_max` columns), one
value shared by all, one value per class of the `geology` column, a straight line in `relief`,
the `calibration.weight` column in the cost, and a site whose record breaks its trials.
"""

from __future__ import annotations

import math
import os
import uuid
from pathlib import Path

import pytest

from hydromodpy.api.verbs import report
from hydromodpy.call import Call
from hydromodpy.campaign.calibrate import calibrate, site_projects
from hydromodpy.config.load import load
from hydromodpy.errors import CalibrationError, HmpError
from hydromodpy.pipeline.calibrate import plan
from hydromodpy.pipeline.run import run
from tests.small_project import TEXT, small

STEADY = TEXT.replace('step = "1 month"\nfirst_period = "steady"', 'regime = "steady"').replace(
    "values = [1.0, 0.4, 0.9, 1.6, 0.2, 0.0, 0.1, 0.0, 0.5, 1.2, 1.4, 0.7]", "value = 0.8"
)

SITES = {"a": 5.0, "b": 10.0, "c": 20.0, "d": 30.0}  # the relief of each site
LAW = {"a": 1e-5, "b": 3e-5, "c": 8e-6, "d": 2e-5}  # the K each site was run with
BOUNDS = {
    "a": ("1e-6", "1e-4"),
    "b": ("2e-6", "2e-4"),
    "c": ("1e-7", "1e-5"),
    "d": ("1e-6", "1e-3"),
}

CAL = """
[sites]
table="{table}"
[calibration]
name="{name}"
method={{ name = "grid", points = 2 }}
max_trials={budget}
uncertainty=false
[calibration.parameters.K]
bounds=["1e-6 m/s","1e-4 m/s"]
scale="log"
{param}
[calibration.targets.head]
observed=[0.0]
variable="head"
cell=[0,5,8]
metric="rmse"
accuracy="0.01 m"
"""

MODES = {
    "independent": ("", 2, "sites.csv"),
    "shared": ('across="shared"', 2, "sites_plain.csv"),
    "classes": ('classes="geology"', 4, "sites_plain.csv"),
    "along": ('along="relief"', 4, "sites_plain.csv"),
    "fail": ('across="shared"', 2, "sites_fail.csv"),
}


def _root() -> Path:
    base = Path(os.environ.get("HMP_TEST_SCRATCH_ROOT", Path.home() / ".cache/hmp-test-scratch"))
    folder = base / uuid.uuid4().hex[:12]
    folder.mkdir(parents=True)
    return folder


@pytest.fixture(scope="module")
def folder():
    """The four sites with their heads observed at cell (0, 5, 8), in three tables."""
    root = _root()
    (root / "project.toml").write_text(STEADY)
    plain, bounds, failing = [], [], []
    header = "site,relief,geology,K_min,K_max,site.synthetic.right_to_left_amplitude,calibration.targets.head.observed,calibration.weight"
    plain.append(
        "site,relief,geology,site.synthetic.right_to_left_amplitude,calibration.targets.head.observed,calibration.weight"
    )
    for site, relief in SITES.items():
        done = run(
            small(
                root,
                f'run.name="t{site}"',
                f"model.K={LAW[site]}",
                f"site.synthetic.right_to_left_amplitude={relief}",
            )
        )
        head = float(done.field("head").values[-1, 0, 5 * 10 + 8])
        weight = 2 if site == "d" else 1
        low, high = BOUNDS[site]
        observed = '"[1.0, 2.0]"' if site == "d" else f"[{head!r}]"
        bounds.append(
            f"{site},{relief},{'granite' if site in 'ab' else 'schist'},{low},{high},{relief},[{head!r}],{weight}"
        )
        plain.append(
            f"{site},{relief},{'granite' if site in 'ab' else 'schist'},{relief},[{head!r}],{weight}"
        )
        failing.append(
            f"{site},{relief},{'granite' if site in 'ab' else 'schist'},{relief},{observed},{weight}"
        )
    (root / "sites.csv").write_text("\n".join([header, *bounds]) + "\n")
    (root / "sites_plain.csv").write_text("\n".join(plain) + "\n")
    (root / "sites_fail.csv").write_text("\n".join(plain[:1] + failing) + "\n")
    return root


def _project(folder: Path, mode: str):
    param, budget, table = MODES[mode]
    file = folder / f"proj_{mode}.toml"
    file.write_text(STEADY + CAL.format(name=mode, param=param, budget=budget, table=table))
    return load(file)


def test_one_value_per_site_with_its_own_bounds(folder):
    session = calibrate(_project(folder, "independent"), parallel=1)
    assert session.status == "completed"
    values = session.site_values
    assert set(values) == set(SITES)
    rows = session.document["phases"][0]["sites"]
    for site in SITES:  # the bounds of each site are the K_min / K_max of its row
        low, high = (float(x) for x in BOUNDS[site])
        assert rows[site]["parameters"]["K"]["low"] == low
        assert rows[site]["parameters"]["K"]["high"] == high
        assert low <= values[site]["K"] <= high
    assert len({round(v["K"], 12) for v in values.values()}) > 1  # not one shared value


def test_one_value_shared_by_all_the_sites_and_the_weights_in_the_cost(folder):
    session = calibrate(_project(folder, "shared"), parallel=1)
    assert session.status == "completed"
    values = session.site_values
    assert len({round(v["K"], 12) for v in values.values()}) == 1  # one value for all
    assert "K" in session.document["phases"][0]["parameters"]  # one unknown
    from hydromodpy.calibration.journal import lines_of

    line = next(iter(lines_of(session.path)))
    cases = line["cases"]
    weighted = (
        cases["a"]["cost"] + cases["b"]["cost"] + cases["c"]["cost"] + 2 * cases["d"]["cost"]
    ) / 5
    assert line["cost"] == pytest.approx(weighted)  # d weighs 2


def test_one_value_per_class_of_a_column(folder):
    session = calibrate(_project(folder, "classes"), parallel=1)
    assert session.status == "completed"
    names = session.document["phases"][0]["parameters"]
    assert set(names) == {"K.granite", "K.schist"}
    values = session.site_values
    assert values["a"]["K"] == values["b"]["K"]  # both granite
    assert values["c"]["K"] == values["d"]["K"]  # both schist


def test_a_straight_line_in_a_column(folder):
    session = calibrate(_project(folder, "along"), parallel=1)
    assert session.status == "completed"
    laws = session.document["phases"][0]["laws"]
    assert len(laws) == 1 and laws[0].startswith("log10 K = ") and "relief" in laws[0]
    best = session.document["best"]["values"]
    low, high = best["K.relief_low"], best["K.relief_high"]
    span = max(SITES.values()) - min(SITES.values())
    for site, relief in SITES.items():
        share = (relief - min(SITES.values())) / span
        expected = 10 ** (
            (1 - share) * (low and __import__("math").log10(low))
            + share * __import__("math").log10(high)
        )
        assert session.site_values[site]["K"] == pytest.approx(expected, rel=1e-9)


@pytest.mark.parametrize("mode", ["independent", "shared", "classes"])
def test_several_starts_on_several_sites(folder, mode):
    param, _, table = MODES[mode]
    file = folder / f"starts_{mode}.toml"
    text = CAL.format(name=f"starts_{mode}", param=param, budget=40, table=table)
    method = '"scipy_nelder_mead"\nstarts=2\nparallel=4'
    text = text.replace('{ name = "grid", points = 2 }', method)
    file.write_text(STEADY + text)
    session = calibrate(load(file))
    phase = session.document["phases"][0]
    searches = phase.get("sites") or {None: phase}
    assert len(searches) == (4 if mode == "independent" else 1)
    page = (session.path / "report.md").read_text()
    assert page.count("played from 2 starts") == len(searches)
    for row in searches.values():
        assert [one["trials"][0] for one in row["starts"]] == [1, 41]
        assert row["best"]["cost"] == min(one["cost"] for one in row["starts"])
    if mode == "independent":  # one K for one head, so both starts of a site end at one K
        for row in searches.values():
            first, second = row["starts"]
            assert first["values"]["K"] == pytest.approx(second["values"]["K"], rel=0.01)
            assert row["best"]["cost"] < 1e-3  # m, the stored head it is fitted on is rounded
    drawn = Path(report(str(session.path))["report"]).read_text()
    assert "could not" not in drawn


def test_one_site_that_fails_makes_the_trial_fail_with_its_name(folder):
    with pytest.raises(CalibrationError, match="on d: "):
        calibrate(_project(folder, "fail"), parallel=1)
    from hydromodpy.calibration.journal import open_session

    session = open_session(folder / "sessions" / "fail")
    assert session.status == "failed"
    assert "on d" in session.document["error"]  # the trial failed with the name of the site
    errors = session.trials()["error"].dropna().unique()
    assert any("2 values are written" in str(error) for error in errors)


def test_the_dry_run_gives_one_row_per_search(folder):
    project = _project(folder, "shared")
    one = plan(project, sites=site_projects(project, Call.local(folder)))
    assert [row["site"] for row in one] == ["a, b, c, d"]


PHASES = """
[calibration.parameters.Sy]
bounds=[0.01, 0.3]
across="shared"
[[calibration.phases]]
name="one"
parameters=["K"]
targets=["head"]
[[calibration.phases]]
name="two"
parameters=["Sy"]
targets=["head"]
"""


def test_the_answer_keeps_the_values_of_every_phase(folder):
    file = folder / "proj_phases.toml"
    _project(folder, "along")
    text = (folder / "proj_along.toml").read_text().replace('name="along"', 'name="phases"')
    file.write_text(text + PHASES)
    session = calibrate(load(file), parallel=1)
    assert set(session.values) == {"K.relief_low", "K.relief_high", "Sy"}
    assert "model.K" not in session.document["fixed"]


def test_a_site_that_cannot_be_prepared_is_named(folder):
    """A session on many sites said what was wrong, and not where."""
    rows = (folder / "sites_plain.csv").read_text().splitlines()
    cells = ["calibration.targets.head.cell", '"[0, 5, 8]"', '"[0, 50, 8]"', *['"[0, 5, 8]"'] * 2]
    lines = [f"{row},{cell}" for row, cell in zip(rows, cells, strict=True)]
    (folder / "sites_cell.csv").write_text("\n".join(lines) + "\n")
    file = folder / "proj_cell.toml"
    file.write_text(STEADY + CAL.format(name="cell", param="", budget=2, table="sites_cell.csv"))
    project = load(file)
    with pytest.raises(HmpError, match=r"HMPY\.E\d+: b: "):
        calibrate(project, parallel=1)
    with pytest.raises(HmpError, match=r"HMPY\.E\d+: b: "):
        plan(project, sites=site_projects(project, Call.local(folder)))
