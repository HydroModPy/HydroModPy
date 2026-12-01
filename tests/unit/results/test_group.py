"""A set of runs names its metrics by metric, at the gauge, in the window of each run's rule.

``RunSet.metrics`` used to pivot every stored metric under ``<metric>_<station>``
(``nse_NANCON``), and ranking guessed the station when one was not given.
Here each run says, in its seal, where its headline NSE was read and on which
window; the columns are ``nse``, ``kge`` ... and the window travels with them.
Runs scored under different rules are not ranked together unless asked.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from hydromodpy.core.exceptions import NothingThereError
from hydromodpy.results.catalog.constants import UnrankedMetricError
from hydromodpy.results.catalog.facade import Catalog
from hydromodpy.results.errors import RunNotSealedError
from hydromodpy.results.metric_rule import DateWindow
from hydromodpy.results.run.group import RunSet
from hydromodpy.results.run.sealed import MixedWindowsError
from hydromodpy.results.run.timeseries import RunTimeseriesMixin
from tests._helpers.metric_rows import GAUGE, headline_row, headline_score
from tests._helpers.run_records import (
    ATTEMPT_ID,
    SIM_ID,
    WINDOW,
    make_identity,
    make_record,
)


class _Directories:
    """A catalog handle that only knows where each run lives."""

    closed = False

    def __init__(self) -> None:
        self.dirs: dict[str, Path] = {}

    def run_dir_for(self, sim_id: str) -> Path:
        return self.dirs[sim_id]


@pytest.fixture(autouse=True)
def _no_index(monkeypatch):
    def _refuse(*_args, **_kwargs):
        raise AssertionError("reading the metrics of a set opened the index")

    monkeypatch.setattr(Catalog, "__init__", _refuse)


def _metrics(values: dict[str, float], window: DateWindow, station: str = GAUGE) -> dict:
    rows = [
        headline_row(
            name, value, station=station, window=window, n_samples=100, metric_rule_version="1"
        )
        for name, value in values.items()
    ]
    # A second station the run also observes: never mixed into the gauge columns.
    rows.append(rows[0].model_copy(update={"station": "OTHER", "value": -5.0}))
    score = headline_score(
        values.get("nse"), station=station, window=window, n_samples=100, metric_rule_version="1"
    )
    return {"metrics": rows, "score": score}


def _seal(catalog: _Directories, root: Path, name: str, index: int, metrics: dict) -> str:
    sim_id = SIM_ID[:-2] + f"{index:02d}"
    record = make_record(**metrics)
    run = record.run.model_copy(update={"sim_id": sim_id, "name": name, "rel_dir": f"runs/{name}"})
    record = record.model_copy(
        update={
            "run": run,
            "identity": make_identity(sim_id=sim_id, attempt_id=ATTEMPT_ID),
            "provenance": record.provenance.model_copy(update={"sim_id": sim_id}),
        }
    )
    run_dir = root / "runs" / name
    run_dir.mkdir(parents=True)
    record.write(run_dir)
    catalog.dirs[sim_id] = run_dir
    return sim_id


@pytest.fixture
def scored(tmp_path):
    """Three sealed runs on one window, and a run that never completed."""
    catalog = _Directories()
    ids = {
        "a": _seal(
            catalog, tmp_path, "a", 1, _metrics({"nse": 0.6, "rmse": 2.0, "pbias": -20.0}, WINDOW)
        ),
        "b": _seal(
            catalog, tmp_path, "b", 2, _metrics({"nse": 0.9, "rmse": 0.5, "pbias": 5.0}, WINDOW)
        ),
        "c": _seal(
            catalog, tmp_path, "c", 3, _metrics({"nse": 0.3, "rmse": 3.0, "pbias": 30.0}, WINDOW)
        ),
    }
    failed = tmp_path / "runs" / "d"
    failed.mkdir(parents=True)
    ids["d"] = SIM_ID[:-2] + "04"
    catalog.dirs[ids["d"]] = failed
    return catalog, ids


def test_metric_columns(scored) -> None:
    catalog, ids = scored
    frame = RunSet(list(ids.values()), catalog).metrics

    assert list(frame.columns[:7]) == [
        "sim_id",
        "station",
        "variable",
        "window_start",
        "window_end",
        "n_samples",
        "metric_rule_version",
    ]
    assert {"nse", "rmse", "pbias"} <= set(frame.columns)
    assert not any("_" + GAUGE in column for column in frame.columns)
    by_id = frame.set_index("sim_id")
    assert by_id.loc[ids["b"], "nse"] == pytest.approx(0.9)
    assert by_id.loc[ids["b"], "station"] == GAUGE
    assert by_id.loc[ids["b"], "window_start"] == WINDOW.start
    # A run that never completed is listed with empty cells.
    assert by_id.loc[ids["d"]].isna().all()


@pytest.mark.parametrize(
    ("metric", "best", "worst"),
    [("nse", "b", "c"), ("rmse", "b", "c"), ("pbias", "b", "c")],
)
def test_best_and_worst(scored, metric, best, worst) -> None:
    catalog, ids = scored
    group = RunSet(list(ids.values()), catalog)

    assert group.best(metric).sim_id == ids[best]
    assert group.worst(metric).sim_id == ids[worst]


def test_sort_by_raw_value(scored) -> None:
    catalog, ids = scored
    group = RunSet(list(ids.values()), catalog)

    assert group.sort_by("nse").sim_ids == [ids["c"], ids["a"], ids["b"]]
    assert group.sort_by("nse", ascending=False).sim_ids == [ids["b"], ids["a"], ids["c"]]


def test_mixed_windows_are_refused(scored, tmp_path) -> None:
    catalog, ids = scored
    other = DateWindow(start=date(2010, 1, 1), end=date(2012, 12, 31))
    late = _seal(catalog, tmp_path, "e", 5, _metrics({"nse": 0.99}, other))
    group = RunSet([*ids.values(), late], catalog)

    with pytest.raises(MixedWindowsError, match="discharge at J0014010, 2010-01-01 to 2012-12-31"):
        group.best("nse")
    assert group.best("nse", mixed_windows=True).sim_id == late


REFUSALS = [
    pytest.param(
        "bias_of_the_day", UnrankedMetricError, "no declared direction", id="no direction"
    ),
    pytest.param("log_nse", UnrankedMetricError, "write 'nse_log'", id="retired name"),
    pytest.param("kge", KeyError, "kge", id="metric not stored"),
]


@pytest.mark.parametrize(("metric", "error", "match"), REFUSALS)
def test_refusals(scored, metric, error, match) -> None:
    catalog, ids = scored
    group = RunSet(list(ids.values()), catalog)

    with pytest.raises(error, match=match):
        group.best(metric)


def test_an_empty_group_has_no_best(scored) -> None:
    catalog, _ = scored

    with pytest.raises(ValueError, match="Empty group"):
        RunSet([], catalog).best("nse")


class _StubRun:
    """A run that scores to a canned frame, or raises a canned error."""

    def __init__(self, sim_id: str, outcome) -> None:
        self.sim_id = sim_id
        self.outcome = outcome

    def _project_root(self) -> Path:
        return Path("project")

    def _answer(self) -> pd.DataFrame:
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    def score(self, windows=None, metrics=None, months=None, station=None) -> pd.DataFrame:
        return self._answer()


def _frame(sim_id: str, **columns) -> pd.DataFrame:
    return pd.DataFrame({"sim_id": [sim_id], "value": [1.0], **columns})


def _stub_set(monkeypatch, outcomes: dict, parameters: pd.DataFrame) -> RunSet:
    runs = [_StubRun(sim_id, outcome) for sim_id, outcome in outcomes.items()]
    monkeypatch.setattr(RunSet, "__iter__", lambda self: iter(runs))
    monkeypatch.setattr(RunSet, "parameters", property(lambda self: parameters))
    return RunSet(list(outcomes), _Directories())


_PARAMETERS = pd.DataFrame({"sim_id": ["s1", "s2"], "K": [1e-5, 2e-5], "value": [7.0, 8.0]})
_SKIPPED = [
    pytest.param(NothingThereError("no series"), id="nothing there"),
    pytest.param(RunNotSealedError("not sealed"), id="not sealed"),
    pytest.param(ValueError("bad window"), id="value error"),
    pytest.param(_frame("s2").iloc[0:0], id="empty frame"),
]


@pytest.mark.parametrize("method", ["score", "score_network"])
@pytest.mark.parametrize("skipped", _SKIPPED)
def test_scoring_skips_a_run_that_gives_nothing(monkeypatch, method, skipped) -> None:
    import hydromodpy.results.derive.stream_network.run_score as run_score

    outcomes = {"s1": _frame("s1"), "s2": skipped}
    group = _stub_set(monkeypatch, outcomes, _PARAMETERS)
    by_sim = {sim_id: outcome for sim_id, outcome in outcomes.items()}

    def _table(run, **_kwargs):
        return by_sim[run.sim_id] if not isinstance(by_sim[run.sim_id], Exception) else _raise(run)

    def _raise(run):
        raise by_sim[run.sim_id]

    monkeypatch.setattr(run_score, "network_score_table", _table)
    table = getattr(group, method)()

    assert table["sim_id"].tolist() == ["s1"]
    # The clashing "value" column gets the prefix, the free one keeps its name.
    assert table["param_value"].tolist() == [7.0]
    assert table["K"].tolist() == [1e-5]


@pytest.mark.parametrize(
    ("method", "message"),
    [
        ("score", "No run of the set has a series to score"),
        ("score_network", "No run of the set has a stream network to score"),
    ],
)
def test_scoring_is_refused_when_no_run_gives_a_row(monkeypatch, method, message) -> None:
    import hydromodpy.results.derive.stream_network.run_score as run_score

    error = NothingThereError("nothing")
    group = _stub_set(monkeypatch, {"s1": error}, _PARAMETERS)

    def _table(run, **_kwargs):
        raise error

    monkeypatch.setattr(run_score, "network_score_table", _table)

    with pytest.raises(NothingThereError, match=message):
        getattr(group, method)()


def test_score_network_shares_geometries_and_passes_the_arguments(monkeypatch) -> None:
    import hydromodpy.results.derive.stream_network.run_score as run_score

    seen: list[dict] = []

    def _table(run, **kwargs):
        seen.append(kwargs)
        return _frame(run.sim_id)

    group = _stub_set(monkeypatch, {"s1": None, "s2": None}, pd.DataFrame())
    monkeypatch.setattr(run_score, "network_score_table", _table)
    table = group.score_network(output="net", window=("2010-01-01", None))

    assert table["sim_id"].tolist() == ["s1", "s2"]
    assert [k["output"] for k in seen] == ["net", "net"]
    assert seen[0]["window"] == ("2010-01-01", None)
    assert seen[0]["project_root"] == Path("project")
    assert seen[0]["geometries"] is seen[1]["geometries"]
    # No parameters at all: the table is returned as it is.
    assert list(table.columns) == ["sim_id", "value"]


def test_timeseries_stacks_the_runs_and_filters_by_column(monkeypatch) -> None:
    import hydromodpy.results.run.group as group_module

    def _series(offset: float) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "station_id": ["G1", "G2", "G1"],
                "variable": ["discharge", "discharge", "head"],
                "source": ["simulated", "observed", "simulated"],
                "time": pd.to_datetime(["2010-01-01"] * 3),
                "value": [offset, offset + 1, offset + 2],
            }
        )

    by_dir = {"a": _series(0.0), "b": _series(10.0)}
    runs = [_StubRun("s1", None), _StubRun("s2", None)]
    for run, name in zip(runs, by_dir, strict=True):
        run.dir = Path("runs") / name
    monkeypatch.setattr(RunSet, "__iter__", lambda self: iter(runs))
    monkeypatch.setattr(group_module, "read_timeseries", lambda path: by_dir[path.name])
    group = RunSet(["s1", "s2"], _Directories())

    everything = group.timeseries()
    assert list(everything.columns) == [
        "sim_id", "run", "station_id", "variable", "source", "time", "value",
    ]  # fmt: skip
    assert len(everything) == 6
    assert everything["run"].tolist() == ["a"] * 3 + ["b"] * 3

    picked = group.timeseries(station="G1", variable="discharge", source="simulated")
    assert picked["sim_id"].tolist() == ["s1", "s2"]
    assert picked["value"].tolist() == [0.0, 10.0]

    # A set with no run gives an empty table that still has the columns.
    monkeypatch.setattr(RunSet, "__iter__", lambda self: iter([]))
    empty = group.timeseries()
    assert empty.empty
    assert list(empty.columns) == list(everything.columns)


class _MixinRun(RunTimeseriesMixin):
    """The score methods of a run, over a canned row, metrics table and series."""

    def __init__(self, metrics: pd.DataFrame) -> None:
        self.dir = Path("runs/a")
        self._sim_id = "s1"
        self.__dict__["metrics"] = metrics

    def _load_row(self) -> dict:
        return {"period_start": None}

    def _project_root(self) -> Path:
        return Path("project")


def _stored_series() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "station_id": ["G1"] * 4,
            "variable": ["discharge"] * 4,
            "source": ["simulated", "observed"] * 2,
            "time": pd.to_datetime(["2010-01-01", "2010-01-01", "2010-01-02", "2010-01-02"]),
            "value": [1.0, 1.0, 2.0, 2.5],
        }
    )


def test_score_without_a_sealed_window_asks_for_one(monkeypatch) -> None:
    import hydromodpy.results.run.timeseries as timeseries_module

    monkeypatch.setattr(timeseries_module, "read_timeseries", lambda path: _stored_series())
    sealed = pd.DataFrame({"window_name": [], "window_start": []})

    with pytest.raises(NothingThereError, match="sealed without a \\[metrics\\] window"):
        _MixinRun(sealed).score()


def test_score_at_an_unknown_station_names_the_stations_held(monkeypatch) -> None:
    import hydromodpy.results.run.timeseries as timeseries_module

    monkeypatch.setattr(timeseries_module, "read_timeseries", lambda path: _stored_series())
    run = _MixinRun(pd.DataFrame())
    windows = {"all": ("2010-01-01", "2010-01-02")}

    with pytest.raises(NothingThereError, match="station 'NOPE'.*It holds: G1"):
        run.score(windows=windows, station="NOPE")


def test_score_network_of_a_run_hands_over_its_project_root(monkeypatch) -> None:
    import hydromodpy.results.derive.stream_network.run_score as run_score

    seen: dict = {}

    def _table(run, **kwargs):
        seen.update(kwargs, run=run)
        return _frame("s1")

    monkeypatch.setattr(run_score, "network_score_table", _table)
    run = _MixinRun(pd.DataFrame())
    table = run.score_network(output="net", window=(None, "2012-01-01"))

    assert table["sim_id"].tolist() == ["s1"]
    assert seen == {
        "run": run,
        "output": "net",
        "window": (None, "2012-01-01"),
        "project_root": Path("project"),
    }
