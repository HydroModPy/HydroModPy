"""The population methods: CMA-ES and differential evolution.

Both walk the unit cube of the bounds and hand their points back on the scale of the search.
Each one asks a whole generation per `yield` and reads the trials of that generation back, so
`parallel` only decides how many of them run at once, never which points are asked: a seed
gives the same points again whatever `parallel`.
"""

from __future__ import annotations

import numpy as np
from pydantic import Field

from hydromodpy.errors import CalibrationError
from hydromodpy.options import Options

from ..method import FAILED_COST, Answer, BudgetSpent, Method, Proposals, best_of
from ..parameters import Space


class CmaEsOptions(Options):
    """CMA-ES in the unit cube of the bounds, from the `cma` package."""

    sigma0: float = Field(0.25, gt=0, description="Step size in the unit cube")
    popsize: int = Field(6, ge=2, description="Points per generation")
    restarts: int = Field(0, ge=0, description="Fresh strategies when one stops before the budget")


def cma_es(space: Space, options: CmaEsOptions, rng: np.random.Generator, budget: int) -> Proposals:
    """Covariance matrix adaptation: one yield per generation, told the whole generation back."""
    try:
        import cma
    except ModuleNotFoundError as exc:
        raise CalibrationError(
            "cma_es needs the cma package, carried by the 'calibration' extra: "
            "pip install 'hydromodpy[calibration]'",
            code="E602",
        ) from exc
    size = space.size
    if budget < options.popsize:
        raise CalibrationError(
            f"a generation plays {options.popsize} trials and max_trials is {budget}: raise it",
            code="E602",
        )
    x0 = space.to_unit(space.start())

    def make_strategy(start: np.ndarray) -> cma.CMAEvolutionStrategy:
        return cma.CMAEvolutionStrategy(
            list(start),
            options.sigma0,
            {
                "popsize": options.popsize,
                "bounds": [[0.0] * size, [1.0] * size],
                # `cma` draws from the generator numpy shares in the process, which another search
                # or the model itself moves: it draws from the one of this search instead
                "randn": lambda *shape: rng.standard_normal(shape),
                "seed": np.nan,
                "verbose": -9,
                # Keeps the bounded one-dimensional case from cma's internal
                # "dimension needed" failure before sigma_vec exists.
                "maxstd_boundrange": 1e20,
            },
        )

    es = make_strategy(x0)
    seen: list = []
    used = 0
    restarts = options.restarts
    settled = False
    says = ""
    try:
        while True:
            if used >= budget and not es.stop():
                break
            if budget - used < options.popsize and not es.stop():
                says = (
                    f"the last {budget - used} trials of the budget do not fit a whole "
                    f"generation of {options.popsize} points, the search stops here"
                )
                break
            if es.stop():
                if restarts > 0:
                    restarts -= 1
                    es = make_strategy(np.clip(x0 + rng.uniform(-0.1, 0.1, size), 0.0, 1.0))
                    continue
                settled = True  # cma's own rule fired and no restart is left
                break
            generation = np.asarray(es.ask(), dtype=float)
            trials = yield space.from_unit(generation)
            used += len(trials)
            seen += trials
            finite = [t.cost for t in trials if not t.failed]
            # A failed trial must rank no better than the worst scored point of its
            # generation. Telling it FAILED_COST instead would put a twelve-decade outlier
            # in the fitness values cma reads its stop rules from, so the failure is told
            # at the worst real cost of the generation, unless every trial failed, where
            # FAILED_COST is the only cost there is.
            worst = max(finite) if finite else FAILED_COST
            es.tell(
                [list(x) for x in generation],
                [t.cost if not t.failed else worst for t in trials],
            )
    except BudgetSpent:
        settled = False
    return Answer(best_of(seen), settled=settled, says=says)


class DeOptions(Options):
    """Differential evolution, best1bin with dithering as in Storn and Price (1997)."""

    popsize: int = Field(
        15,
        ge=1,
        description="Points per generation, times the number of parameters, less on a small budget",
    )
    tol: float = Field(0.01, ge=0, description="Relative spread of the costs at which it stops")


RECOMBINATION = 0.7
"""Probability a dimension of the trial vector comes from the mutant, scipy's default."""

MUTATION = (0.5, 1.0)
"""Range the scale factor F is drawn from, the dithering of Storn and Price."""

GENERATIONS = 5
"""Generations a budget has room for, at the least: the population shrinks to leave them."""


def scipy_de(space: Space, options: DeOptions, rng: np.random.Generator, budget: int) -> Proposals:
    """Differential evolution: one yield per generation of trial vectors, best1bin."""
    from scipy.stats import qmc

    size = space.size
    # A small budget is better spent on generations than on members. Five members at least: a
    # move takes the best one and two others.
    pop = max(5, min(options.popsize * size, budget // GENERATIONS))
    unit = qmc.LatinHypercube(size, rng=rng).random(pop)
    seen: list = []
    settled = False
    try:
        trials = yield space.from_unit(unit)
        seen += trials
        cost = np.array([t.cost for t in trials])
        while len(seen) < budget and not settled:
            # the last generation plays the members the budget has room for
            moved = _mutants(unit, cost, rng)[: budget - len(seen)]
            trials = yield space.from_unit(moved)
            seen += trials
            for i, trial in enumerate(trials):
                if trial.cost < cost[i]:
                    unit[i], cost[i] = moved[i], trial.cost
            # scipy's stop rule, on the costs of the members that have one
            scored = cost[cost < FAILED_COST]
            settled = scored.size >= 2 and bool(
                np.std(scored) <= options.tol * abs(np.mean(scored))
            )
    except BudgetSpent:
        settled = False
    return Answer(best_of(seen), settled=settled)


def _mutants(unit: np.ndarray, cost: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """One trial vector per member: the best one, moved by the difference of two others."""
    pop, size = unit.shape
    best, scale = unit[int(np.argmin(cost))], rng.uniform(*MUTATION)
    crosses = rng.random((pop, size)) < RECOMBINATION
    crosses[np.arange(pop), rng.integers(size, size=pop)] = True  # one dimension moves at least
    out = np.empty((pop, size))
    for i in range(pop):
        first, second = rng.choice(np.delete(np.arange(pop), i), size=2, replace=False)
        out[i] = np.where(crosses[i], best + scale * (unit[first] - unit[second]), unit[i])
    # drawn again inside, as scipy does: cut at the bound, the members would pile up on it
    outside = (out < 0.0) | (out > 1.0)
    out[outside] = rng.random(int(outside.sum()))
    return out


METHODS = {
    "cma_es": Method(cma_es, CmaEsOptions),
    "scipy_de": Method(scipy_de, DeOptions),
}
