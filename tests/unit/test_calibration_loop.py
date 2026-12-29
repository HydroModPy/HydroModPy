"""The loop of a search: what ends it, what it counts, and what it does with a cost that misbehaves."""

from __future__ import annotations

import math
import time

import numpy as np
import pytest

from hydromodpy.calibration.method import Answer, Method, Score
from hydromodpy.calibration.parameters import Parameter, Space
from hydromodpy.calibration.search import Search, search
from hydromodpy.errors import CalibrationError
from hydromodpy.pipeline.search import sample_of

UNIT = {"x": Parameter(0.0, 1.0)}


def names(n: int) -> dict[str, Parameter]:
    return {f"x{k}": Parameter(0.0, 1.0) for k in range(n)}


def rough(values: dict[str, float]) -> float:
    x = np.array(list(values.values()))
    return float(np.sin(37.0 * x.sum()) ** 2 + np.sum((x - 0.3) ** 2))


@pytest.mark.parametrize(
    ("n", "budget"), [(1, 1), (2, 2), (3, 18), (3, 27), (4, 29), (4, 35), (4, 36)]
)
def test_a_batch_the_budget_cuts_ends_the_search_on_its_best_trial(n: int, budget: int) -> None:
    found = search(rough, names(n), method="scipy_nelder_mead", max_trials=budget)
    assert len(found.trials) <= budget
    assert found.status in ("budget", "settled")
    assert found.best.cost == min(trial.cost for trial in found.trials)


def test_five_errors_in_a_row_are_counted_in_the_order_of_the_trials() -> None:
    """Trial 3 is slow and good: the errors around it are not five in a row, whatever `parallel`."""

    def cost(values: dict[str, float]) -> float:
        number = round(values["x"] * 19) + 1
        if number == 3:
            time.sleep(0.3)
        if number in (1, 2, 4, 5, 6):
            raise RuntimeError("no water")
        return values["x"]

    for parallel in (1, 3):
        found = search(cost, UNIT, method="grid", points=20, max_trials=20, parallel=parallel)
        assert (found.status, len(found.trials)) == ("settled", 20)


@pytest.mark.parametrize("given", [None, "a word", np.zeros(3)])
def test_a_cost_that_is_no_number_is_a_trial_that_failed(given) -> None:
    def cost(values: dict[str, float]):
        return given if values["x"] == 0.5 else values["x"]

    for parallel in (1, 2):
        found = search(cost, UNIT, method="grid", points=5, max_trials=5, parallel=parallel)
        assert [trial.failed for trial in found.trials] == [False, False, True, False, False]
        assert found.trials[2].error


def test_a_signed_misfit_that_is_no_number_is_no_root() -> None:
    def cost(values: dict[str, float]) -> Score:
        signed = math.nan if values["x"] == 0.5 else 1.0 + values["x"]
        return Score(1.0, signed=signed)

    with pytest.raises(CalibrationError, match="one sign between the bounds"):
        search(cost, UNIT, method="bisection")


def test_a_sweep_point_that_fails_beside_the_root_leaves_enough_trials() -> None:
    def cost(values: dict[str, float]) -> Score:
        if abs(values["x"] - 2 / 6) < 1e-9:
            raise RuntimeError("dry")
        return Score(abs(values["x"] - 0.3), signed=values["x"] - 0.3)

    found = search(cost, UNIT, method="bisection")
    assert found.settled and found.values["x"] == pytest.approx(0.3, abs=0.01)


def test_no_guess_is_played_once_no_trial_is_left() -> None:
    calls = []

    def cost(values: dict[str, float]) -> Score:
        calls.append(values["x"])
        return Score(abs(values["x"] - 0.3), signed=values["x"] - 0.3)

    search(cost, UNIT, method="bisection", max_trials=8, parallel=8)
    assert len(calls) == 8


def test_a_method_that_raised_raises_again() -> None:
    def broken(space, options, rng, budget):
        yield [[0.5]]
        raise CalibrationError("nothing to follow", code="E602")

    seeking = Search(UNIT, method=Method(broken))
    seeking.tell(seeking.ask()[0], 1.0)
    for _ in range(2):
        with pytest.raises(CalibrationError, match="nothing to follow"):
            seeking.ask()


def test_the_answer_of_a_method_may_be_beaten_by_the_batch_it_never_read() -> None:
    def pairs(space, options, rng, budget):
        first = yield [[0.9], [0.8]]
        try:
            yield [[0.1], [0.0]]
        except Exception:
            return Answer(first[1], settled=False)

    found = search(lambda p: p["x"], UNIT, method=Method(pairs), max_trials=3)
    assert (found.status, found.values["x"]) == ("budget", 0.1)


def test_two_searches_of_cma_do_not_share_their_random_numbers() -> None:
    """The model may draw from the generator numpy shares in the process, and so may another search."""
    space = Space(names(2))

    def quiet(values: dict[str, float]) -> float:
        return rough(values)

    def noisy(values: dict[str, float]) -> float:
        np.random.rand(3)
        return rough(values)

    played = [
        [tuple(trial.point) for trial in search(cost, space, method="cma_es", max_trials=24).trials]
        for cost in (quiet, noisy)
    ]
    assert played[0] == played[1]


def test_cma_starts_where_it_is_told_under_a_normal_prior() -> None:
    parameters = {"x": Parameter(0.0, 1.0, prior="normal", start=0.9)}
    found = search(lambda p: 1.0, parameters, method="cma_es", sigma0=1e-3, max_trials=6)
    assert np.mean([trial.values["x"] for trial in found.trials]) == pytest.approx(0.9, abs=0.01)


def test_cma_that_runs_out_of_trials_did_not_settle() -> None:
    assert search(rough, names(2), method="cma_es", max_trials=12).status == "budget"


def test_the_simplex_does_not_stop_on_bounds_narrower_than_its_tolerance() -> None:
    parameters = {"K": Parameter(1e-7, 1e-4), "Sy": Parameter(0.01, 0.0105)}
    found = search(lambda p: abs(p["K"] - 8e-5), parameters, max_trials=200)
    assert found.values["K"] == pytest.approx(8e-5, rel=0.01)


def test_the_zoom_reads_a_margin_around_a_negative_cost() -> None:
    found = search(lambda p: (p["x"] - 0.3) ** 2 - 5.0, UNIT, method="lhs_zoom", levels=[8, 6])
    low, high = found.answer.bracket
    assert low < 0.3 < high


def test_the_chain_walks_on_narrow_bounds() -> None:
    def cost(values: dict[str, float]) -> Score:
        return Score(1.0, log_likelihood=-0.5 * ((values["Ss"] - 5e-5) / 2e-5) ** 2)

    parameters = {"Ss": Parameter(1e-6, 1e-4)}
    found = search(cost, parameters, method="da_mh_gp", max_trials=80, n_init=8, chain_length=60)
    assert len(np.unique(found.sample()["Ss"])) > 5
    kept = sample_of(found)
    assert [one["Ss"] for one in kept] == found.sample()["Ss"].tolist()  # fewer than the draws kept


def test_cma_plays_its_whole_budget_when_no_generation_fits_its_end() -> None:
    found = search(rough, names(2), method="cma_es", popsize=6, max_trials=16)
    assert (len(found.trials), found.status) == (16, "budget")
    assert found.best.cost == min(trial.cost for trial in found.trials)
