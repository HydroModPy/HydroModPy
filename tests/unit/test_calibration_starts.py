"""A search played from several starts, on costs whose minima are known, so no model is solved."""

from __future__ import annotations

import dataclasses
import math

import numpy as np
import pytest

from hydromodpy.calibration import Parameter, Space, search
from hydromodpy.calibration.options import CalibrationOptions, ReportNumbers
from hydromodpy.calibration.starts import endings, far_apart, good_ranges, spread, together
from hydromodpy.errors import CalibrationError
from hydromodpy.pipeline.calibrate import two_answers
from hydromodpy.pipeline.search import starts_of

SPACE = Space({"K": Parameter(1e-7, 1e-3, scale="log", start=1e-6), "Sy": Parameter(0.0, 0.3)})
SHALLOW, DEEP = (-6.0, 0.10), (-3.5, 0.20)  # log10 K and Sy of the two minima


def two_valleys(values, shallow=0.02) -> float:
    """Two bowls: the one near the start is `shallow` above the other."""
    x, y = math.log10(values["K"]), values["Sy"]
    bowls = (
        (x - at[0]) ** 2 + ((y - at[1]) / 0.1) ** 2 + low
        for at, low in ((SHALLOW, 1.0 + shallow), (DEEP, 1.0))
    )
    return min(bowls)


def one_valley(values) -> float:
    return 1.0 + (math.log10(values["K"]) + 5.0) ** 2 + ((values["Sy"] - 0.1) / 0.1) ** 2


def played(cost, starts, method="scipy_nelder_mead", budget=120):
    """The searches as `pipeline.search.search_group` plays them."""
    spaces = spread(SPACE, starts, seed=0)
    found = {
        k * budget: search(cost, one, method=method, max_trials=budget, seed=k)
        for k, one in enumerate(spaces)
    }
    return together(SPACE, found, seed=0), endings(spaces, found, {}, budget)


def test_the_first_start_is_the_one_asked_and_the_others_share_out_the_bounds():
    spaces = spread(SPACE, 5, seed=3)
    assert spaces[0] is SPACE and spread(SPACE, 1, seed=3) == [SPACE]
    others = np.array([one.to_unit(one.start()) for one in spaces[1:]])
    # a Latin hypercube: one start in each quarter of each parameter
    assert np.sort(np.floor(4 * others), axis=0).tolist() == [[k, k] for k in range(4)]
    again = [one.start().tolist() for one in spread(SPACE, 5, seed=3)]
    assert again == [one.start().tolist() for one in spaces]


def test_one_start_ends_in_the_valley_it_is_in_and_several_find_the_deeper_one():
    alone, _ = played(two_valleys, 1)
    assert math.log10(alone.values["K"]) == pytest.approx(SHALLOW[0], abs=0.02)
    several, rows = played(two_valleys, 5)
    assert math.log10(several.values["K"]) == pytest.approx(DEEP[0], abs=0.02)
    assert several.best.cost == pytest.approx(1.0, abs=1e-3)
    # both valleys were seen, 2 % apart in cost: within 10 % the data do not choose, within 1 % yes
    assert far_apart(SPACE, rows, share=0.1, apart=0.1)
    assert not far_apart(SPACE, rows, share=0.01, apart=0.1)


def test_every_start_of_one_valley_ends_at_one_place():
    found, rows = played(one_valley, 5)
    assert not far_apart(SPACE, rows, share=0.1, apart=0.1)
    ends = [math.log10(row["values"]["K"]) for row in rows]
    assert np.ptp(ends) < 0.02 and all(row["settled"] for row in rows)
    assert found.settled


def test_a_trial_has_one_number_whatever_its_start():
    found, rows = played(one_valley, 3, budget=50)
    numbers = [trial.number for trial in found.trials]
    assert len(set(numbers)) == len(numbers) and numbers == sorted(numbers)
    for k, row in enumerate(rows):
        first, last = row["trials"]
        assert first == 50 * k + 1 and last <= 50 * (k + 1)
    assert next(t for t in found.trials if t.number == found.best.number).values == found.values


def test_a_start_without_an_answer_says_why():
    spaces = spread(SPACE, 2, seed=0)
    found = {0: search(one_valley, SPACE, method="scipy_nelder_mead", max_trials=40)}
    rows = endings(spaces, found, {40: "the model is dry"}, 40)
    assert (rows[1]["values"], rows[1]["error"]) == (None, "the model is dry")
    assert not far_apart(SPACE, rows, 0.1, 0.1)


def test_a_start_that_was_cut_short_is_no_second_answer():
    _, rows = played(two_valleys, 5, budget=8)
    assert not any(row["settled"] for row in rows)
    assert not far_apart(SPACE, rows, share=0.1, apart=0.1)


def test_the_good_trials_give_the_width_of_the_valley():
    """On a grid the range is the one of the cost itself: 1 + x2 <= 1.1 gives x within 0.316."""
    found = search(
        lambda values: 1.0 + (math.log10(values["K"]) + 5.0) ** 2,
        {"K": Parameter(1e-7, 1e-3, scale="log")},
        method="grid",
        points=401,
        max_trials=401,
    )
    good = good_ranges(found, 0.1)
    low, high = (math.log10(v) for v in good["ranges"]["K"])
    assert (low, high) == pytest.approx((-5.31, -4.69), abs=1e-6)
    assert good["trials"] == 63
    assert good_ranges(found, 0.0) is None  # the best trial is alone, it has no range


def test_the_session_warns_of_two_answers_and_names_the_phase():
    _, rows = played(two_valleys, 5)
    parameters = {name: dataclasses.asdict(one) for name, one in SPACE.parameters.items()}
    phase = {"name": "storage", "parameters": parameters, "starts": rows}
    (said,) = two_answers([phase, {"name": "skipped"}], ReportNumbers())
    assert said.startswith("two starts of storage ended as good as each other")
    (said,) = two_answers([{"name": "storage", "sites": {"nancon": phase}}], ReportNumbers())
    assert "storage at nancon" in said
    assert two_answers([phase], ReportNumbers(good_cost_share=0.01)) == []


def test_a_phase_without_a_start_plays_once_unless_it_asks_for_more():
    tables = {
        "parameters": {"K": {"bounds": [1e-7, 1e-3]}, "Sy": {"bounds": [0.01, 0.3]}},
        "targets": {"q": {"kind": "network"}},
        "starts": 3,
    }
    phases = [
        {"name": "k", "parameters": ["K"], "targets": ["q"]},
        {"name": "sy", "parameters": ["Sy"], "targets": ["q"], "starts": 2},
    ]
    options = CalibrationOptions.model_validate(tables | {"phases": phases})
    k, sy = options.steps()
    assert [starts_of(options, one, "scipy_nelder_mead") for one in (k, sy)] == [3, 2]
    assert starts_of(options, k, "grid") == 1
    with pytest.raises(CalibrationError, match="grid has no start"):
        starts_of(options, sy, "grid")
