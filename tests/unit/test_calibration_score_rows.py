"""The rows of the table `metrics` a run of a calibration holds, from the parts of its cost."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from hydromodpy.calibration.targets import (
    NetworkTarget,
    Ready,
    ReadyNetwork,
    ReadySeries,
    SeriesTarget,
    score_rows,
)
from hydromodpy.runs.score import Observed
from hydromodpy.store import conform

FIT, CHECK = ("2001-01-01", "2001-12-31"), ("2002-01-01", "2002-12-31")


def record(size: int) -> Observed:
    """`size` measurements and one step nobody measured."""
    return Observed(np.append(np.ones(size), np.nan), np.arange(size + 1.0), 1.0)


def series(stations: list[str], metric: str, sizes: list[int], checked=None) -> ReadySeries:
    return ReadySeries(
        SeriesTarget(observed="data.discharge", metric=metric),
        "discharge",
        [SimpleNamespace(name=name) for name in stations],
        [record(size) for size in sizes],
        checked,
        written=False,
        accuracy=1.0,
        known_accuracy=False,
        needs=frozenset(),
        period=FIT,
        check_period=CHECK if checked else None,
    )


def test_a_score_is_the_metric_and_not_its_cost():
    targets = {
        "q": series(["Q1", "Q2"], "nse", [5, 7], [record(2), record(3)]),
        "low": series(["Q1"], "rmse", [4]),
        "streams": ReadyNetwork(NetworkTarget(), None, 25.0),
    }
    parts = {"q": 0.2, "q.check": 0.5, "q.Q1": 0.1, "q.Q2": 0.3, "low": 0.04, "streams": 12.0}
    parts["streams.mean_recharge"] = 1e-9
    sizes = {"q": 12, "q.check": 5, "q.Q1": 5, "q.Q2": 7, "low": 3}
    rows = conform("metrics", score_rows(Ready(targets, {}, {}), parts, sizes))
    keys = ["window_name", "window_role", "station_id", "variable", "metric"]
    assert rows[keys].agg(" ".join, axis=1).tolist() == [
        "q calibration all discharge nse",
        "q calibration Q1 discharge nse",
        "q calibration Q2 discharge nse",
        "q check check all discharge nse",
        "low calibration Q1 discharge rmse",
        "streams calibration catchment network distance_gap",
    ]
    assert rows["value"].tolist() == pytest.approx([0.8, 0.9, 0.7, 0.5, 0.04, 12.0])
    assert rows["n_samples"].tolist()[:5] == [12, 5, 7, 5, 3]  # one date of `low` lost
    assert rows["n_samples"].isna().tolist() == [False] * 5 + [True]
    assert [str(day) for day in rows["window_start"][:5]] == [FIT[0]] * 3 + [CHECK[0], FIT[0]]
