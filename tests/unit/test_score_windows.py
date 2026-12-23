"""The months of a score: which steps of a run a window keeps."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from hydromodpy.config.sites import SitesOptions, WindowOptions
from hydromodpy.runs.score import steps_in


def edges(first: str, last: str, step: str) -> tuple[np.ndarray, np.ndarray]:
    """The starts and ends of the steps from `first` to `last`."""
    days = pd.date_range(first, last, freq=step).to_numpy("datetime64[s]")
    return days[:-1], days[1:]


def test_a_daily_flow_counts_on_the_days_of_the_months():
    starts, ends = edges("2001-01-01", "2002-01-01", "D")
    summer = steps_in(starts, ends, "mean", None, [6, 7, 8, 9])
    assert int(summer.sum()) == 30 + 31 + 31 + 30
    assert starts[summer][0] == np.datetime64("2001-06-01")
    assert ends[summer][-1] == np.datetime64("2001-10-01")


def test_a_step_of_a_flow_needs_all_its_months():
    starts = np.array(["2001-05-20", "2001-06-01", "2001-08-25"], dtype="datetime64[s]")
    ends = np.array(["2001-06-01", "2001-07-01", "2001-09-05"], dtype="datetime64[s]")
    assert steps_in(starts, ends, "mean", None, [6]).tolist() == [False, True, False]
    assert steps_in(starts, ends, "mean", None, [8, 9]).tolist() == [False, False, True]
    assert steps_in(starts, ends, "mean", None, [5, 7]).tolist() == [True, False, False]


def test_a_state_counts_in_the_month_of_the_end_of_its_step():
    starts, ends = edges("2001-01-01", "2002-01-01", "MS")
    # the step of May ends on 1 June: the state is read on that day
    assert np.flatnonzero(steps_in(starts, ends, "point", None, [6])).tolist() == [4]


def test_months_and_period_both_cut():
    starts, ends = edges("2001-01-01", "2003-01-01", "MS")
    both = steps_in(starts, ends, "mean", ("2002-01-01", None), [1, 2])
    assert np.flatnonzero(both).tolist() == [12, 13]
    assert steps_in(starts, ends, "mean", None, None).all()


@pytest.mark.parametrize(
    ("given", "says"),
    [
        ({"start": "2002-01-01", "end": "2001-01-01"}, "start <= end"),
        ({"months": [13]}, "less than or equal to 12"),
        ({"months": []}, "at least 1 item"),
        ({"metrics": ["distance_gap"]}, "no metric 'distance_gap' for a series"),
    ],
)
def test_a_window_that_cannot_score_is_refused(given, says):
    with pytest.raises(ValidationError, match=says):
        WindowOptions(name="w", **given)


def test_two_windows_of_one_name_are_refused():
    with pytest.raises(ValidationError, match="two windows are named dry, rename one"):
        SitesOptions(table="sites.csv", windows=[{"name": "dry"}, {"name": "dry"}])
