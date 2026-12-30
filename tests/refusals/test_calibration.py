"""Refusals of the calibration, one input per row: the class, the code, the start of the sentence.

The rows of the tables are the `raise` of `calibration/options.py`, `targets.py`,
`parameters.py`, `sharing.py`, `search.py`, `methods/`, `pipeline/calibrate.py`,
`pipeline/trial.py` and `campaign/calibrate.py`, read one by one. The options refusals are
written in a project file and read by `load`; the target refusals are met by `plan`, which
prepares every phase without a solve; the search refusals are played on a bowl.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from hydromodpy.api.verbs import check
from hydromodpy.calibration.journal import case_line, line_of, open_journal, open_session
from hydromodpy.calibration.method import Score
from hydromodpy.calibration.methods import method_named
from hydromodpy.calibration.options import ParameterOptions
from hydromodpy.calibration.parameters import Parameter, Space
from hydromodpy.calibration.search import Search, search
from hydromodpy.calibration.sharing import shared
from hydromodpy.calibration.targets import NetworkTarget, check_the_exits
from hydromodpy.config.load import load, read
from hydromodpy.errors import CalibrationError, ConfigError, DataError, ResultsError
from hydromodpy.pipeline.calibrate import (
    SiteProject,
    calibrate,
    options_of,
    plan,
    promote,
)
from hydromodpy.pipeline.trial import bounds_in_si, si_at
from tests.small_project import TEXT, small, small_file, write_record

DAYS = pd.date_range("2001-01-01", "2001-12-31")
Q = pd.Series(0.01 + 0.001 * np.sin(np.arange(365) / 30), DAYS)

CAL_HEAD = """
[calibration]
[calibration.parameters.K]
bounds=["1e-6 m/s","1e-3 m/s"]
scale="log"
"""


def loaded(scratch: Path, text: str):
    """The small project with `text` written after it."""
    file = small_file(scratch)
    file.write_text(file.read_text() + text)
    return load(file)


def with_records(scratch: Path, text: str, stations=("Q1",)):
    """The small project, its discharge records, and `text` written after it."""
    write_record(
        scratch,
        "discharge",
        "m3/s",
        {name: (500.0, 500.0 + 10 * k, Q) for k, name in enumerate(stations)},
    )
    return loaded(
        scratch,
        '[data.discharge]\nsources=[{ source = "file", path = "discharge", unit = "m3/s" }]\n'
        + text,
    )


# -- the options, read from a project file ---------------------------------------------------------

OPTIONS_ROWS = [
    (
        '[calibration.targets.t]\nkind="nope"\nobserved="data.discharge"\nmetric="rmse"',
        "t: no kind nope, use series, network, balance",
    ),
    (
        '[calibration.targets.t]\nobserved="xx"\nmetric="rmse"',
        'observed = "xx" is no record, write "data.<kind>"',
    ),
    (
        '[calibration.targets.t]\nobserved="data.discharge"\nmetric="rmse"\nwhen="last"',
        "when goes with written values, a record has its own dates",
    ),
    (
        '[calibration.targets.t]\nobserved="data.runoff"\nmetric="rmse"',
        "write the variable that data.runoff observes",
    ),
    (
        '[calibration.targets.t]\nobserved=[1.0]\nmetric="rmse"',
        "written values need the variable they measure",
    ),
    (
        '[calibration.targets.t]\nobserved=[1.0]\nvariable="head"\nstations=["A"]\nmetric="rmse"',
        "written values have no stations, give at, cell, lake or boundary",
    ),
    (
        '[calibration.targets.t]\nobserved="data.discharge"\nmetric="distance_gap"',
        "distance_gap compares stream networks, not a series",
    ),
    (
        '[calibration.targets.t]\nobserved="data.discharge"\nmetric="nope"',
        "no metric 'nope' to fit on",
    ),
    (
        '[calibration.targets.t]\nobserved="data.discharge"\nmetric="rmse"\n[[calibration.phases]]\nname="p"\nparameters=["K"]\ntargets=["t"]\n[[calibration.phases]]\nname="p"\nparameters=["K"]\ntargets=["t"]',
        "phase p is written twice",
    ),
    (
        '[calibration.targets.t]\nobserved="data.discharge"\nmetric="rmse"\n[[calibration.phases]]\nname="p"\nparameters=["Z"]\ntargets=["t"]',
        "phase p names the parameter Z, there is K",
    ),
    (
        '[calibration.targets.t]\nobserved="data.discharge"\nmetric="rmse"\n[[calibration.phases]]\nname="p"\nparameters=["K"]\ntargets=["z"]',
        "phase p names the target z, there is t",
    ),
    (
        '[calibration.targets.t]\nobserved="data.discharge"\nmetric="rmse"\n[[calibration.phases]]\nname="p"\nparameters=["K"]\ntargets=["t"]\nbounds={ Z = [1, 2] }',
        "phase p names the parameter Z, there is K",
    ),
    (
        '[calibration.targets.t]\nobserved="data.discharge"\nmetric="rmse"\n[[calibration.phases]]\nname="p"\nparameters=["K"]\ntargets=["t"]\nafter="q"',
        "phase p comes after q, which is no phase before it",
    ),
    (
        '[calibration.targets.t]\nobserved="data.discharge"\nmetric="rmse"\n[calibration.parameters.Sy]\nbounds=[0.01, 0.2]\n[[calibration.phases]]\nname="p"\nparameters=["K"]\ntargets=["t"]',
        "no phase looks for Sy, remove it",
    ),
]


@pytest.mark.parametrize(("text", "part"), OPTIONS_ROWS)
def test_the_options_of_a_project_are_refused(scratch, text, part):
    with pytest.raises(ConfigError) as caught:
        loaded(scratch, CAL_HEAD + text)
    assert caught.value.code == "E101"
    assert part in str(caught.value)


def test_a_method_table_without_a_name_is_refused():
    from hydromodpy.calibration.options import method_of

    with pytest.raises(ValueError, match="has no name, write name = ..."):
        method_of({"sweep": 5})


# -- the parameters and the sharing, called directly ---------------------------------------------------

ONE = {"K": Parameter(1e-7, 1e-3, scale="log")}
TWO = {"K": Parameter(1e-7, 1e-3, scale="log"), "Sy": Parameter(0.01, 0.3)}


def bowl(values):
    return Score(cost=float(values["K"]), signed=1.0)


def unsigned(values):
    return Score(cost=float(values["K"]))


def always_failing(values):
    raise RuntimeError("boom")


KERNEL_ROWS = [
    ("bounds not ordered", lambda: Parameter(1.0, 1.0), "E101", "are not a low then a high value"),
    (
        "log of zero",
        lambda: Parameter(0.0, 1.0, scale="log"),
        "E101",
        "a log scale needs positive bounds",
    ),
    ("start outside", lambda: Parameter(1.0, 2.0, start=3.0), "E101", "outside the bounds"),
    ("empty space", lambda: Space({}), "E101", "needs one parameter at least"),
    (
        "shared, different bounds",
        lambda: shared(
            {"K": ParameterOptions(bounds=(1e-6, 1e-4), across="shared")},
            {"a": {"K": Parameter(1e-6, 1e-4)}, "b": {"K": Parameter(1e-5, 1e-3)}},
            {"a": {}, "b": {}},
        ),
        "E101",
        "the sites share K and give it different bounds",
    ),
    (
        "a line on one value",
        lambda: shared(
            {"K": ParameterOptions(bounds=(1e-6, 1e-4), along="relief")},
            {"a": {"K": Parameter(1e-6, 1e-4)}, "b": {"K": Parameter(1e-6, 1e-4)}},
            {"a": {"relief": 5.0}, "b": {"relief": 5.0}},
        ),
        "E101",
        "K follows relief, which is 5 on every site",
    ),
    (
        "a missing column",
        lambda: shared(
            {"K": ParameterOptions(bounds=(1e-6, 1e-4), classes="geology")},
            {"a": {"K": Parameter(1e-6, 1e-4)}, "b": {"K": Parameter(1e-6, 1e-4)}},
            {"a": {}, "b": {"geology": "granite"}},
        ),
        "E101",
        "K reads the column geology, which the site a does not have",
    ),
    (
        "a line on a word",
        lambda: shared(
            {"K": ParameterOptions(bounds=(1e-6, 1e-4), along="relief")},
            {"a": {"K": Parameter(1e-6, 1e-4)}, "b": {"K": Parameter(1e-6, 1e-4)}},
            {"a": {"relief": "high"}, "b": {"relief": 5.0}},
        ),
        "E101",
        "K follows relief in a line, and the site a has 'high' there",
    ),
    (
        "one-parameter method",
        lambda: Search(TWO, method="bisection"),
        "E602",
        "looks for one parameter and got K, Sy",
    ),
    ("no such method", lambda: method_named("nope"), "E602", "no method 'nope'"),
    (
        "grid points name another parameter",
        lambda: search(bowl, ONE, method="grid", max_trials=4, points={"K": 2, "Z": 2}),
        "E602",
        "points names K, Z and the parameters are K",
    ),
    (
        "grid of one point",
        lambda: search(bowl, ONE, method="grid", max_trials=4, points=1),
        "E602",
        "a grid needs two points at least",
    ),
    (
        "grid larger than the budget",
        lambda: search(bowl, ONE, method="grid", max_trials=4, points=5),
        "E602",
        "the grid has 5 points and max_trials is 4",
    ),
    (
        "zoom levels over the budget",
        lambda: search(bowl, ONE, method="lhs_zoom", max_trials=4, levels=[8, 4]),
        "E602",
        "the levels [8, 4] play 12 trials",
    ),
    (
        "sweep over the budget",
        lambda: search(bowl, ONE, method="bisection", max_trials=2),
        "E602",
        "the sweep plays 7 trials and max_trials is 2",
    ),
    (
        "bracket without a change of sign",
        lambda: search(bowl, ONE, method="bisection", max_trials=30),
        "E602",
        "one sign between the bounds",
    ),
    (
        "bisection on an unsigned misfit",
        lambda: search(unsigned, ONE, method="bisection", max_trials=30, signed=True),
        "E602",
        "no trial of the sweep over K gave a signed misfit",
    ),
    (
        "step names another parameter",
        lambda: search(
            bowl,
            TWO,
            method="da_mh_gp",
            max_trials=6,
            chain_length=2,
            burn_in=0,
            n_init=2,
            step={"K": 0.1, "Z": 0.1},
        ),
        "E602",
        "step names K, Z and the parameters are K, Sy",
    ),
    (
        "step not positive",
        lambda: search(
            bowl,
            TWO,
            method="da_mh_gp",
            max_trials=6,
            chain_length=2,
            burn_in=0,
            n_init=2,
            step=-0.1,
        ),
        "E602",
        "step must be positive on every parameter",
    ),
    (
        "chain without an accuracy",
        lambda: search(
            unsigned, ONE, method="da_mh_gp", max_trials=6, chain_length=2, burn_in=0, n_init=2
        ),
        "E602",
        "da_mh_gp needs the accuracy of the targets",
    ),
    (
        "burn-in as long as the chain",
        lambda: search(bowl, TWO, method="da_mh_gp", chain_length=20, burn_in=20),
        "E602",
        "burn_in < chain_length, the burn-in has to leave states of the chain",
    ),
    (
        "points pushed apart in one dimension",
        lambda: search(bowl, ONE, method="lhs", max_trials=8, spread="lloyd"),
        "E602",
        "in two dimensions or more, and there is one parameter",
    ),
    (
        "no trial",
        lambda: search(bowl, ONE, method="random_search", max_trials=0),
        "E602",
        "max_trials is 0: give one trial at least",
    ),
    (
        "nothing at once",
        lambda: search(bowl, ONE, method="random_search", parallel=0),
        "E602",
        "parallel is 0: play one trial at least",
    ),
    (
        "budget under one generation",
        lambda: search(bowl, TWO, method="cma_es", max_trials=3),
        "E602",
        "a generation plays 6 trials and max_trials is 3",
    ),
    (
        "result before the end",
        lambda: Search(ONE, method="random_search", max_trials=2).result(),
        "E600",
        "the search is not over, tell every trial first",
    ),
    (
        "every trial failed",
        lambda: search(always_failing, ONE, method="random_search", max_trials=3),
        "E600",
        "none of the 3 trials gave a score",
    ),
    (
        "no sample from a point method",
        lambda: search(bowl, ONE, method="random_search", max_trials=2).sample(),
        "E602",
        "gives a point, not a sample",
    ),
]


@pytest.mark.parametrize(("label", "thunk", "code", "part"), KERNEL_ROWS)
def test_a_search_or_a_parameter_is_refused(label, thunk, code, part):
    with pytest.raises((CalibrationError, ConfigError)) as caught:
        thunk()
    assert caught.value.code == code
    assert part in str(caught.value)


# -- the targets, met by plan without a solve ------------------------------------------------------------

STEADY = TEXT.replace('step = "1 month"\nfirst_period = "steady"', 'regime = "steady"').replace(
    "values = [1.0, 0.4, 0.9, 1.6, 0.2, 0.0, 0.1, 0.0, 0.5, 1.2, 1.4, 0.7]", "value = 0.8"
)
BALANCE = '[calibration.targets.b]\nmetric="mean_gap"'

PLAN_ROWS = [
    (
        "no record of the kind",
        '[calibration.targets.t]\nobserved="data.runoff"\nvariable="discharge"\nmetric="rmse"',
        ("Q1",),
        "E601",
        "target t: no record of runoff was loaded",
    ),
    (
        "station not in the record",
        '[calibration.targets.t]\nobserved="data.discharge"\nmetric="rmse"\nstations=["ZZ"]',
        ("Q1",),
        "E601",
        "no station ZZ in [data.discharge]",
    ),
    (
        "one place, two stations",
        '[calibration.targets.t]\nobserved="data.discharge"\nmetric="rmse"\nat=[500, 500]',
        ("Q1", "Q2"),
        "E601",
        "one place and 2 stations, name the station",
    ),
    (
        "cell not active",
        '[calibration.targets.t]\nobserved=[1.0]\nvariable="head"\ncell=[5, 0, 0]\nmetric="rmse"',
        ("Q1",),
        "E601",
        "the cell [5, 0, 0] is not an active cell of the mesh",
    ),
    (
        "no such boundary",
        '[calibration.targets.t]\nobserved=[1.0]\nvariable="head"\nboundary="sea"\nmetric="rmse"',
        ("Q1",),
        "E601",
        "no fixed-head boundary sea",
    ),
    (
        "an efficiency on one observation",
        '[calibration.targets.t]\nobserved=[1.0]\nvariable="head"\ncell=[0, 5, 8]\nmetric="nse"',
        ("Q1",),
        "E601",
        "nse needs several observations and the run has 1 on its steps",
    ),
    (
        "no mapped streams",
        '[calibration.targets.streams]\nobserved="data.hydrography"\nmetric="distance_gap"',
        ("Q1",),
        "E601",
        "target streams: data.hydrography holds no mapped streams",
    ),
    (
        "bfi on steps that are not daily",
        '[calibration.targets.t]\nobserved="data.discharge"\nmetric="bfi_error"',
        ("Q1",),
        "E901",
        "bfi_error reads a daily series and this run has steps of",
    ),
    (
        "bfi on a head series",
        '[calibration.targets.t]\nobserved=[1.0]\nvariable="head"\ncell=[0, 5, 8]\nmetric="bfi_error"',
        ("Q1",),
        "E901",
        "bfi_error reads a discharge and the variable is head",
    ),
    (
        "a balance takes one gauge",
        '[calibration.targets.b]\nmetric="mean_gap"',
        ("Q1", "Q2"),
        "E601",
        "target b: a balance takes one gauge, name it with stations",
    ),
    (
        "a balance in steady state",
        BALANCE,
        ("Q1",),
        "E601",
        "a balance compares calendar years, give [run] start and end and",
    ),
    (
        "a gauge that covers no year",
        BALANCE,
        ("Q1",),
        "E601",
        "the gauge covers no calendar year of the run at 90 %",
    ),
]


@pytest.mark.parametrize(("label", "target", "stations", "code", "part"), PLAN_ROWS)
def test_a_target_is_refused_at_its_prepare(scratch, label, target, stations, code, part):
    if label == "a balance in steady state":
        file = small_file(scratch, STEADY)
        write_record(scratch, "discharge", "m3/s", {name: (500.0, 500.0, Q) for name in stations})
        file.write_text(
            file.read_text()
            + '[data.discharge]\nsources=[{ source = "file", path = "discharge", unit = "m3/s" }]\n'
            + CAL_HEAD
            + target
        )
    elif label == "a gauge that covers no year":
        short = pd.Series(0.01, pd.date_range("2001-01-01", "2001-01-15"))
        write_record(
            scratch, "discharge", "m3/s", {name: (500.0, 500.0, short) for name in stations}
        )
        file = small_file(scratch)
        file.write_text(
            file.read_text()
            + '[data.discharge]\nsources=[{ source = "file", path = "discharge", unit = "m3/s" }]\n'
            + CAL_HEAD
            + target
        )
    else:
        project = with_records(scratch, CAL_HEAD + target, stations)
        file = project.root / "project.toml"
    with pytest.raises((CalibrationError, ResultsError)) as caught:
        plan(load(file))
    assert caught.value.code == code
    assert part in str(caught.value)


def test_an_empty_observed_network_is_refused(scratch):
    import geopandas as gpd

    gpd.GeoDataFrame(geometry=[], crs="EPSG:2154").to_file(scratch / "streams.gpkg")
    project = with_records(
        scratch,
        '[data.hydrography]\nsources=[{ source = "file", path = "streams.gpkg" }]\n'
        + CAL_HEAD
        + '[calibration.targets.streams]\nobserved="data.hydrography"\nmetric="distance_gap"',
    )
    with pytest.raises(DataError, match="E201.*every hydrography source answered no reach"):
        plan(project)


@pytest.mark.parametrize(
    "key, change, part",
    [
        ("model.K", "", None),
        ("model.K", 'model.drain.conductance = "1e-3 m2/s"', r"\[model.drain\]"),
        ("model.K.factor", 'model.drain.conductance = "1e-3 m2/s"', r"\[model.drain\]"),
        ("model.K", "model.drain.conductance = 0.0", None),
        ("model.Sy", 'model.drain.conductance = "1e-3 m2/s"', None),
        ("model.drain.conductance", 'model.drain.conductance = "1e-3 m2/s"', None),
        ("model.K", "model.streams.main = { bed_K = 1e-5 }", r"\[model.streams\]"),
        ("model.K", "model.streams.main = { bed_K = 0.0 }", None),
        ("model.K", "model.streams.main = { connected_to_aquifer = false }", None),
        (
            "model.K",
            "model.lakes.pond = { initial_stage = 20.0, bed_leakance = 1e-7 }",
            r"\[model.lakes\]",
        ),
        ("model.K", "model.lakes.pond = { initial_stage = 20.0, bed_leakance = 0.0 }", None),
    ],
)
def test_k_is_not_fitted_on_the_streams_beside_a_fixed_exit(key, change, part, scratch):
    """The streams give K over the recharge, only while the conductance of the exits follows K."""
    lake = ['data.lake_geometry = "lakes.shp"'] if "lakes" in change else []
    project = small(scratch, *([change] if change else []), *lake)
    targets = {"streams": NetworkTarget()}
    if part is None:
        said = check_the_exits(targets, [key], project.model)
        assert bool(said) == (key == "model.Sy")
        return
    with pytest.raises(CalibrationError, match="E601.*" + part):
        check_the_exits(targets, [key], project.model)


def test_a_phase_only_narrows_the_bounds_of_a_parameter(scratch):
    text = (
        '[calibration.targets.level]\nobserved=[1.0]\nvariable="head"\ncell=[0,5,8]\nmetric="rmse"\n'
        '[[calibration.phases]]\nname="one"\nparameters=["K"]\ntargets=["level"]\n'
        'bounds={ K = ["1e-7 m/s", "1e-4 m/s"] }\n'
    )
    with pytest.raises(ConfigError, match="E101.*phase one looks for K between 1e-07 and 0.0001"):
        plan(loaded(scratch, CAL_HEAD + text))


def test_a_phase_beside_a_fixed_exit_is_refused_before_the_first_one(scratch):
    """The second phase means nothing, so the first one is not played for hours before it."""
    phases = (
        '[calibration.targets.level]\nobserved=[1.0]\nvariable="head"\ncell=[0,5,8]\nmetric="rmse"\n'
        '[calibration.targets.streams]\nobserved="data.hydrography"\nmetric="distance_gap"\n'
        '[[calibration.phases]]\nname="one"\nparameters=["K"]\ntargets=["level"]\n'
        '[[calibration.phases]]\nname="two"\nparameters=["K"]\ntargets=["streams"]\n'
    )
    loaded(scratch, CAL_HEAD + phases)
    project = small(scratch, 'model.drain.conductance = "1e-3 m2/s"')
    with pytest.raises(CalibrationError, match=r"E601.*\[model.drain\]"):
        calibrate(project)
    assert not list(scratch.glob("sessions/*"))


# -- the pipeline and the campaign -------------------------------------------------------------------------


def test_a_project_with_a_sites_table_is_refused_by_the_single_site_calibrate(scratch):
    file = small_file(scratch)
    (scratch / "sites.csv").write_text("site\na\n")
    file.write_text(
        file.read_text()
        + '[sites]\ntable="sites.csv"\n'
        + CAL_HEAD
        + '[calibration.targets.t]\nobserved=[1.0]\nvariable="head"\ncell=[0,5,8]\nmetric="rmse"'
    )
    with pytest.raises(ConfigError, match=r"E101.*the project has a \[sites\] table"):
        calibrate(load(file))


def test_a_project_without_a_calibration_section_is_refused(scratch):
    with pytest.raises(ConfigError, match=r"E102.*no \[calibration\]"):
        options_of(load(small_file(scratch)))


def test_an_unknown_phase_of_until_is_refused(scratch):
    project = with_records(
        scratch, CAL_HEAD + '[calibration.targets.t]\nobserved="data.discharge"\nmetric="rmse"'
    )
    with pytest.raises(ConfigError, match="E101.*no phase nope, there is all"):
        calibrate(project, until="nope")


def test_a_parameter_without_bounds_is_refused(scratch):
    project = with_records(
        scratch,
        '[calibration]\n[calibration.parameters.K]\nscale="log"\n[calibration.targets.t]\nobserved="data.discharge"\nmetric="rmse"',
    )
    with pytest.raises(ConfigError, match="E101.*has no bounds on"):
        calibrate(project)


def test_a_bisection_on_an_unsigned_target_is_refused(scratch):
    project = with_records(
        scratch,
        '[calibration]\nmethod="bisection"\nmax_trials=9\n[calibration.parameters.K]\nbounds=["1e-6 m/s","1e-3 m/s"]\nscale="log"\n[calibration.targets.t]\nobserved="data.discharge"\nmetric="rmse"',
    )
    with pytest.raises(
        CalibrationError, match="E602.*follows a misfit that has a sign, which the targets"
    ):
        calibrate(project)
    with pytest.raises(CalibrationError, match="E602.*follows a misfit that has a sign"):
        check(project.root / "project.toml", set=['run.mode="calibration"'])  # nothing prepared


def test_a_key_that_is_no_number_is_refused(scratch):
    project = load(small_file(scratch))
    with pytest.raises(ConfigError, match="E101.*run.name holds a table or a text"):
        si_at(project, "run.name")
    with pytest.raises(ConfigError, match="E101.*a parameter cannot write run.name"):
        bounds_in_si(read(project.root / "project.toml"), "run.name", ("a", "b"))


def _sites_project(scratch: Path, rows: str, calibration: str, sites_extra: str = ""):
    (scratch / "sites.csv").write_text(rows)
    file = small_file(scratch)
    file.write_text(file.read_text() + '[sites]\ntable="sites.csv"\n' + sites_extra + calibration)
    return load(file)


def test_a_campaign_without_a_sites_table_is_refused(scratch):
    from hydromodpy.campaign.calibrate import calibrate as campaign_calibrate

    project = loaded(
        scratch,
        CAL_HEAD
        + '[calibration.targets.t]\nobserved=[1.0]\nvariable="head"\ncell=[0,5,8]\nmetric="rmse"',
    )
    with pytest.raises(ConfigError, match=r"E102.*no \[sites\]"):
        campaign_calibrate(project)


def test_cases_or_a_design_in_the_sites_table_are_refused(scratch):
    from hydromodpy.call import Call
    from hydromodpy.campaign.calibrate import site_projects

    project = _sites_project(
        scratch,
        "site\na\n",
        CAL_HEAD
        + '[calibration.targets.t]\nobserved=[1.0]\nvariable="head"\ncell=[0,5,8]\nmetric="rmse"',
        sites_extra="cases={ c = {} }\n",
    )
    with pytest.raises(ConfigError, match="E101.*cases and design are runs to play"):
        site_projects(project, Call.local(project.root))


def test_bounds_columns_that_come_one_at_a_time_are_refused(scratch):
    from hydromodpy.call import Call
    from hydromodpy.campaign.calibrate import site_projects

    project = _sites_project(
        scratch,
        "site,K_min\na,1e-6\nb,1e-6\n",
        CAL_HEAD
        + '[calibration.targets.t]\nobserved=[1.0]\nvariable="head"\ncell=[0,5,8]\nmetric="rmse"',
    )
    with pytest.raises(
        ConfigError, match="E101.*the bounds of K take two columns, K_min and K_max"
    ):
        site_projects(project, Call.local(project.root))


def test_a_phase_that_mixes_a_shared_value_and_per_site_ones_is_refused(scratch):
    from hydromodpy.campaign.calibrate import calibrate as campaign_calibrate

    project = _sites_project(
        scratch,
        "site\na\nb\n",
        '[calibration]\n[calibration.parameters.K]\nbounds=["1e-6 m/s","1e-3 m/s"]\nscale="log"\nacross="shared"\n[calibration.parameters.Sy]\nbounds=[0.01, 0.2]\n[calibration.targets.t]\nobserved=[1.0]\nvariable="head"\ncell=[0,5,8]\nmetric="rmse"\n[[calibration.phases]]\nname="p"\nparameters=["K","Sy"]\ntargets=["t"]',
    )
    with pytest.raises(ConfigError, match="E101.*put them in two phases"):
        campaign_calibrate(project)


def test_a_promote_without_its_trial_or_its_site_is_refused(scratch):
    journal = open_journal(scratch, "s", "asked")
    journal.write(
        phases=[{"name": "all", "status": "completed"}],
        runs={},
        sources=[],
        sites=["a", "b"],
        keys={"K": "model.K"},
    )
    score = Score(cost=1.0)
    journal.add(
        line_of(
            "all",
            None,
            1,
            {"K": 1e-5},
            score,
            {site: case_line("key", {"K": 1e-5}, score, series=None) for site in ("a", "b")},
        )
    )
    session = open_session(scratch / "sessions" / "s")
    with pytest.raises(Exception, match="E002.*has no trial 99 in all"):
        promote(session, 99)
    with pytest.raises(Exception, match="E001.*name one"):
        promote(session, 1)


SHARED_AND_NOT = (
    '[calibration.parameters.Sy]\nbounds=[0.01, 0.3]\nacross="shared"\n'
    '[calibration.targets.level]\nobserved=[1.0]\nvariable="head"\ncell=[0,5,8]\nmetric="rmse"\n'
)


@pytest.mark.parametrize(
    "text, part",
    [
        (
            '[calibration.targets.b]\nmetric="mean_gap"\ncheck_period=[2001-01-01, 2001-12-31]',
            "check_period is read on a series, not on a balance",
        ),
        (
            '[calibration.targets.n]\nobserved="data.hydrography"\nmetric="distance_gap"\n'
            "check_period=[2001-01-01, 2001-12-31]",
            "check_period is read on a series, not on a network",
        ),
        (
            '[calibration.targets.b]\nmetric="mean_gap"\n[[calibration.phases]]\nname="soil"\n'
            'parameters=["K"]\ntargets=["b"]\ncheck_period=[2001-01-01, 2001-12-31]',
            "the phase soil has a check_period and no series target",
        ),
    ],
)
def test_a_check_period_nobody_reads_is_refused(scratch, text, part):
    with pytest.raises(ConfigError, match="E101.*" + part):
        plan(loaded(scratch, CAL_HEAD + text), prepare=False)


def test_a_session_check_period_without_a_series_is_refused(scratch):
    text = CAL_HEAD.replace(
        "[calibration]\n", "[calibration]\ncheck_period=[2001-01-01, 2001-12-31]\n"
    )
    with pytest.raises(ConfigError, match="E101.*no phase has one"):
        plan(loaded(scratch, text + '[calibration.targets.b]\nmetric="mean_gap"'), prepare=False)


@pytest.mark.parametrize("dry", [plan, calibrate])
def test_a_shared_value_beside_one_per_site_is_refused_before_any_solve(scratch, dry):
    text = CAL_HEAD + SHARED_AND_NOT
    project = loaded(scratch, text)
    sites = {name: SiteProject(project) for name in ("a", "b")}
    with pytest.raises(ConfigError, match="E101.*on each site beside a value"):
        dry(project, sites=sites)
    assert not list(scratch.glob("sessions/*/trials.jsonl"))


def test_k_is_not_fitted_on_the_streams_when_the_floor_of_the_drains_holds(scratch):
    """At 1e-6 m/s a cell of 100 m gives 1e-2 m2/s: a floor of 0.1 m2/s holds every drain."""
    import geopandas as gpd
    from shapely.geometry import LineString

    gpd.GeoDataFrame(
        geometry=[LineString([(50.0, 550.0), (950.0, 550.0)])], crs="EPSG:2154"
    ).to_file(scratch / "streams.gpkg")
    project = loaded(
        scratch,
        '[data.hydrography]\nsources=[{ source = "file", path = "streams.gpkg" }]\n'
        + CAL_HEAD
        + '[calibration.targets.streams]\nobserved="data.hydrography"\nmetric="distance_gap"',
    )
    floored = load(project.root / "project.toml", set={"model.drain.floor": 0.1})
    with pytest.raises(CalibrationError, match="E601.*floor = 0.1 m2/s holds"):
        plan(floored)
    plan(load(project.root / "project.toml", set={"model.drain.floor": 1e-8}))


def test_a_session_check_period_read_by_a_later_phase_lets_the_first_one_play(scratch):
    head = CAL_HEAD.replace(
        "[calibration]\n", "[calibration]\ncheck_period=[2001-01-01, 2001-12-31]\n"
    )
    text = head + (
        '[calibration.targets.b]\nmetric="mean_gap"\n'
        '[calibration.targets.level]\nobserved=[1.0]\nvariable="head"\ncell=[0,5,8]\nmetric="rmse"\n'
        '[[calibration.phases]]\nname="soil"\nparameters=["K"]\ntargets=["b"]\n'
        '[[calibration.phases]]\nname="flow"\nparameters=["K"]\ntargets=["level"]\n'
    )
    rows = plan(loaded(scratch, text), until="soil", prepare=False)
    assert [row["phase"] for row in rows] == ["soil"]


def test_a_check_says_the_method_chosen_when_none_is_written(scratch):
    text = CAL_HEAD + (
        '[calibration.targets.b]\nmetric="mean_gap"\n'
        '[calibration.targets.level]\nobserved=[1.0]\nvariable="head"\ncell=[0,5,8]\nmetric="rmse"\n'
        '[[calibration.phases]]\nname="soil"\nparameters=["K"]\ntargets=["b"]\n'
        '[[calibration.phases]]\nname="flow"\nparameters=["K"]\ntargets=["level"]\n'
        '[[calibration.phases]]\nname="both"\nparameters=["K"]\ntargets=["b"]\nmethod="grid"\n'
    )
    rows = plan(loaded(scratch, text), prepare=False)
    assert [row["method"] for row in rows] == ["bisection", "scipy_nelder_mead", "grid"]


SERIES = '[calibration.targets.t]\nobserved="data.discharge"\nmetric="rmse"\n'


@pytest.mark.parametrize(
    ("period", "beside", "refused"),
    [
        ("[2001-01-01, 2001-06-30]", "[2001-06-30, 2001-12-31]", True),
        ("[2001-01-01, 2001-06-30]", "[2001-07-01, 2001-12-31]", False),
        (None, "[2001-07-01, 2001-12-31]", True),
    ],
    ids=["one_day", "apart", "whole_record"],
)
def test_a_check_period_that_shares_a_day_with_the_fit_is_refused(scratch, period, beside, refused):
    text = CAL_HEAD + SERIES + f"check_period={beside}\n"
    if period:
        text += f"period={period}\n"
    project = with_records(scratch, text)
    if not refused:
        plan(project, prepare=False)
        return
    with pytest.raises(ConfigError, match="E101.*check_period of target t.*holds days"):
        plan(project, prepare=False)


def test_a_discharge_without_runoff_is_said(scratch):
    with pytest.warns(UserWarning, match="target t: the model has no runoff"):
        plan(with_records(scratch, CAL_HEAD + SERIES))


def test_two_piezometers_in_one_cell_are_said(scratch):
    level = pd.Series(20.0 + np.sin(np.arange(365) / 30), DAYS)
    places = {"P1": (510.0, 510.0, level), "P2": (520.0, 520.0, level), "P3": (710.0, 510.0, level)}
    write_record(scratch, "groundwater_level", "m", places)
    text = '[data.groundwater_level]\nsources=[{ source = "file", path = "groundwater_level", unit = "m" }]\n'
    target = '[calibration.targets.t]\nobserved="data.groundwater_level"\nmetric="rmse"\n'
    with pytest.warns(UserWarning, match="target t: P1 and P2 are in one cell"):
        plan(loaded(scratch, text + CAL_HEAD + target))


def test_a_station_loaded_twice_is_said(scratch):
    text = CAL_HEAD + SERIES
    project = with_records(scratch, text)
    source = '{ source = "file", path = "discharge", unit = "m3/s" }'
    file = project.root / "project.toml"
    file.write_text(file.read_text().replace(f"[{source}]", f"[{source}, {source}]"))
    with pytest.warns(UserWarning, match="loads Q1 more than once"):
        plan(load(file))


def test_a_site_whose_own_period_holds_the_check_days_is_refused(scratch):
    project = with_records(scratch, CAL_HEAD + SERIES + "check_period=[2001-07-01, 2001-12-31]\n")

    def sites(last: str) -> dict[str, SiteProject]:
        file = project.root / "project.toml"
        ends = {"a": "2001-06-30", "b": last}
        key = "calibration.period"
        return {k: SiteProject(load(file, set={key: ["2001-01-01", v]})) for k, v in ends.items()}

    plan(project, sites=sites("2001-06-30"), prepare=False)
    with pytest.raises(ConfigError, match="E101.*2001-01-01 to 2001-08-31"):
        plan(project, sites=sites("2001-08-31"), prepare=False)
