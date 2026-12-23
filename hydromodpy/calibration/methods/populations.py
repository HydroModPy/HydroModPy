"""The population methods: CMA-ES and differential evolution.

Both walk the unit cube of the bounds and hand their points back on the scale of the search.
Each one asks a whole generation per `yield` and reads the trials of that generation back, so
`parallel` only decides how many of them run at once, never which points are asked: a seed
gives the same points again whatever `parallel`.
"""

from __future__ import annotations

import numpy as np
from pydantic import field_validator

from hydromodpy.errors import CalibrationError
from hydromodpy.options import Options, dev, expert

from ..method import FAILED_COST, Answer, BudgetSpent, Method, Proposals, best_of
from ..parameters import Space


class CmaEsOptions(Options):
    """CMA-ES in the unit cube of the bounds, from the `cma` package."""

    sigma0: float = expert(
        0.25,
        gt=0,
        unit="-",
        description="First step size, as a share of the bounds of each parameter. A larger "
        "value searches wider before it closes.",
    )
    popsize: int = expert(
        6,
        ge=2,
        description="Points per generation. A larger generation is more robust and needs more "
        "trials.",
    )
    restarts: int = expert(
        0, ge=0, description="Fresh strategies started when one stops before the budget."
    )
    restart_spread: float = dev(
        0.1,
        ge=0,
        le=1,
        unit="-",
        description="How far a fresh strategy starts from the first start point, drawn evenly "
        "within this share of the bounds on each side.",
    )


def cma_es(space: Space, options: CmaEsOptions, rng: np.random.Generator, budget: int) -> Proposals:
    """Covariance matrix adaptation: one yield per generation, told the whole generation back.

    Parameters
    ----------
    space : Space
        Parameters of the search.
    options : CmaEsOptions
        Options of the method.
    rng : np.random.Generator
        Random generator, the source of every draw.
    budget : int
        Number of trials the method may ask for.

    Yields
    ------
    Proposals
        Generator of one generation at a time that returns an `Answer`.

    Raises
    ------
    CalibrationError
        When the cma package is missing or `budget` is below one generation.
    """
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
        """Build a CMA-ES strategy that starts at a point.

        Parameters
        ----------
        start : np.ndarray
            Start point in the unit cube of the bounds, (size,). From `Space.to_unit` or set in
            `calibration.methods.populations.cma_es`.

        Returns
        -------
        cma.CMAEvolutionStrategy
            The strategy.
        """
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
                    spread = options.restart_spread
                    es = make_strategy(np.clip(x0 + rng.uniform(-spread, spread, size), 0.0, 1.0))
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

    popsize: int = expert(
        15,
        ge=1,
        description="Points per generation, times the number of parameters, less on a small "
        "budget.",
    )
    tol: float = expert(
        0.01,
        ge=0,
        unit="-",
        description="Relative spread of the costs of the generation at which the search stops.",
    )
    recombination: float = expert(
        0.7,
        ge=0,
        le=1,
        unit="-",
        description="Probability that a parameter of a new point comes from the mutant. 0.7 is "
        "the default of scipy.",
    )
    mutation: tuple[float, float] = expert(
        (0.5, 1.0),
        unit="-",
        description="Range the scale factor F of the mutation is drawn from, the dithering of "
        "Storn and Price (1997). A larger F moves farther.",
    )
    min_generations: int = expert(
        5,
        ge=1,
        description="Generations a budget has room for, at the least: the population shrinks to "
        "leave them.",
    )
    min_members: int = dev(
        5,
        ge=3,
        description="Smallest population. A move takes the best member and two others, so "
        "three at least.",
    )

    @field_validator("mutation")
    @classmethod
    def _mutation_rises(cls, value: tuple[float, float]) -> tuple[float, float]:
        """The mutation range goes from its low value to its high one, between 0 and 2."""
        if not 0 <= value[0] <= value[1] <= 2:
            raise ValueError(f"{value} is no [low, high] between 0 and 2")
        return value


def scipy_de(space: Space, options: DeOptions, rng: np.random.Generator, budget: int) -> Proposals:
    """Differential evolution: one yield per generation of trial vectors, best1bin.

    Parameters
    ----------
    space : Space
        Parameters of the search.
    options : DeOptions
        Options of the method.
    rng : np.random.Generator
        Random generator, the source of every draw.
    budget : int
        Number of trials the method may ask for.

    Yields
    ------
    Proposals
        Generator of one generation at a time that returns an `Answer`.
    """
    from scipy.stats import qmc

    size = space.size
    # a small budget is better spent on generations than on members
    pop = max(options.min_members, min(options.popsize * size, budget // options.min_generations))
    unit = qmc.LatinHypercube(size, rng=rng).random(pop)
    seen: list = []
    settled = False
    try:
        trials = yield space.from_unit(unit)
        seen += trials
        cost = np.array([t.cost for t in trials])
        while len(seen) < budget and not settled:
            # the last generation plays the members the budget has room for
            moved = _mutants(unit, cost, rng, options)[: budget - len(seen)]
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


def _mutants(
    unit: np.ndarray, cost: np.ndarray, rng: np.random.Generator, options: DeOptions
) -> np.ndarray:
    """One trial vector per member: the best one, moved by the difference of two others.

    Parameters
    ----------
    unit : np.ndarray
        Members of the population in the unit cube of the bounds, (pop, size). Set in
        `calibration.methods.populations.scipy_de`.
    cost : np.ndarray
        Cost of each member, (pop,). Set in `calibration.methods.populations.scipy_de`.
    rng : np.random.Generator
        Random generator, the source of every draw.
    options : DeOptions
        Options of the method.

    Returns
    -------
    np.ndarray
        Trial vectors, (pop, size), in the unit cube.
    """
    pop, size = unit.shape
    best, scale = unit[int(np.argmin(cost))], rng.uniform(*options.mutation)
    crosses = rng.random((pop, size)) < options.recombination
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
