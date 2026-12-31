"""The plans: every point is chosen before the first trial, or level by level.

- `grid`: the same number of steps along each parameter, bounds included.
- `random_search`: independent draws from the prior.
- `lhs`: a Latin hypercube (McKay, Beckman and Conover 1979). The range of each parameter is cut in
  as many equal parts as there are trials, and each part holds one trial.
- `lhs_zoom`: a Latin hypercube over the bounds, then others over the zone where the cost stays
  close to the best one. For one parameter whose cost may have several dips, where a bisection or a
  simplex would keep the first one it meets.

A plan does not depend on `parallel`, and a trial that fails leaves a hole in it.
"""

from __future__ import annotations

import math
from typing import Literal

import numpy as np

from hydromodpy.errors import CalibrationError
from hydromodpy.options import Options, expert
from hydromodpy.scoring import parse_cost_margin

from ..method import Answer, Method, Proposals, Trial, best_of
from ..parameters import Space


# %% grid
class GridOptions(Options):
    """A grid. Without `points`, as many along each parameter as the budget allows."""

    points: int | dict[str, int] | None = expert(
        None,
        description="Points along each parameter, one number or one per parameter by name.",
        unset="as many as max_trials allows",
        examples=[{"K": 9, "Sy": 5}],
    )
    auto_points: int = expert(
        5,
        ge=2,
        description="Points along each parameter when neither points nor max_trials says it. "
        "It sets the number of trials of the grid.",
    )


def _grid_shape(space: Space, options: GridOptions) -> list[int] | None:
    """The points along each parameter, None when nothing says it.

    Parameters
    ----------
    space : Space
        Parameters of the search.
    options : GridOptions
        Options of the method.

    Returns
    -------
    list[int] | None
        Points along each parameter, None when `points` is unset.

    Raises
    ------
    CalibrationError
        When `points` does not name the parameters or one has under two points.
    """
    if options.points is None:
        return None
    if isinstance(options.points, int):
        shape = [options.points] * space.size
    else:
        if set(options.points) != set(space.names):
            raise CalibrationError(
                f"points names {', '.join(options.points)} and the parameters are "
                f"{', '.join(space.names)}: give one number for each",
                code="E602",
            )
        shape = [options.points[name] for name in space.names]
    if min(shape) < 2:
        raise CalibrationError("a grid needs two points at least per parameter", code="E602")
    return shape


def grid(space: Space, options: GridOptions, rng: np.random.Generator, budget: int) -> Proposals:
    """Every combination of evenly spaced values, on the scale of the search.

    Parameters
    ----------
    space : Space
        Parameters of the search.
    options : GridOptions
        Options of the method.
    rng : np.random.Generator
        Random generator of the method interface, not used here.
    budget : int
        Number of trials the method may ask for.

    Yields
    ------
    Proposals
        Generator that yields every point at once.

    Raises
    ------
    CalibrationError
        When the grid has more points than `budget`.
    """
    shape = _grid_shape(space, options)
    if shape is None:
        # the largest n with n^size <= budget, corrected for the rounding of the root
        side = int(round(budget ** (1.0 / space.size)))
        side -= side**space.size > budget
        shape = [max(side, 2)] * space.size
    if math.prod(shape) > budget:
        raise CalibrationError(
            f"the grid has {math.prod(shape)} points and max_trials is {budget}: raise it or ask "
            "for fewer points",
            code="E602",
        )
    axes = [np.linspace(*ends, n) for *ends, n in zip(space.low, space.high, shape, strict=True)]
    yield np.stack(np.meshgrid(*axes, indexing="ij"), axis=-1).reshape(-1, space.size)


# %% random_search
def random_search(
    space: Space, options: Options, rng: np.random.Generator, budget: int
) -> Proposals:
    """Independent draws from the prior.

    Parameters
    ----------
    space : Space
        Parameters of the search.
    options : Options
        Options of the method.
    rng : np.random.Generator
        Random generator, the source of every draw.
    budget : int
        Number of trials the method may ask for.

    Yields
    ------
    Proposals
        Generator that yields every point at once.
    """
    yield space.draw(budget, rng)


# %% lhs
class LhsOptions(Options):
    """A Latin hypercube of `max_trials` points."""

    spread: Literal["random-cd", "lloyd"] | None = expert(
        None,
        description="Method of scipy that pushes the points apart, for a more even cover.",
        unset="they stay as they are drawn",
        examples=["random-cd"],
    )


def _hypercube(n: int, size: int, spread: str | None, rng: np.random.Generator) -> np.ndarray:
    """Draw a Latin hypercube in the unit cube.

    Parameters
    ----------
    n : int
        Number of points.
    size : int
        Number of dimensions.
    spread : str | None
        Value of the `optimization` argument of the scipy sampler, None to leave the draw as is.
        From `LhsOptions.spread` or `ZoomOptions.spread`.
    rng : np.random.Generator
        Random generator that gives the seed.

    Returns
    -------
    np.ndarray
        Points, (n, size), in [0, 1].
    """
    from scipy.stats import qmc

    seed = int(rng.integers(2**32))  # the name of this argument changed between two scipy
    return qmc.LatinHypercube(size, optimization=spread, seed=seed).random(n)


def lhs(space: Space, options: LhsOptions, rng: np.random.Generator, budget: int) -> Proposals:
    """One Latin hypercube over the prior.

    Parameters
    ----------
    space : Space
        Parameters of the search.
    options : LhsOptions
        Options of the method.
    rng : np.random.Generator
        Random generator, the source of every draw.
    budget : int
        Number of trials the method may ask for.

    Yields
    ------
    Proposals
        Generator that yields every point at once.

    Raises
    ------
    CalibrationError
        When `spread` is lloyd with one parameter.
    """
    if options.spread == "lloyd" and space.size == 1:
        raise CalibrationError(
            'spread = "lloyd" pushes points apart in two dimensions or more, and there is one '
            "parameter: remove it",
            code="E602",
        )
    yield space.from_unit(_hypercube(budget, space.size, options.spread, rng))


# %% lhs_zoom
class ZoomOptions(Options):
    """A Latin hypercube, then one per level in the zone the level before left."""

    levels: list[int] = expert(
        [24, 16],
        min_length=2,
        description="Points of each level, the widest first. Their sum is the number of trials.",
        examples=[[30, 20, 10]],
    )
    margin: str = expert(
        "5%",
        description="A cost this far from the best one stays in the zone, a share such as `5%` "
        "or a length such as `25 m`. A wider margin zooms less.",
        examples=["25 m"],
    )
    spread: Literal["random-cd"] | None = expert(
        None,
        description="Method of scipy that pushes the points apart, for a more even cover.",
        unset="they stay as they are drawn",
        examples=["random-cd"],
    )


def lhs_zoom(
    space: Space, options: ZoomOptions, rng: np.random.Generator, budget: int
) -> Proposals:
    """Latin hypercubes that close on the zone of the low costs, for one parameter.

    Parameters
    ----------
    space : Space
        Parameters of the search.
    options : ZoomOptions
        Options of the method.
    rng : np.random.Generator
        Random generator, the source of every draw.
    budget : int
        Number of trials the method may ask for.

    Yields
    ------
    Proposals
        Generator that yields one level at a time and returns an `Answer`.

    Raises
    ------
    CalibrationError
        When a level has under two points or their sum exceeds `budget`.
    """
    if min(options.levels) < 2 or sum(options.levels) > budget:
        raise CalibrationError(
            f"the levels {options.levels} play {sum(options.levels)} trials, two at least per "
            f"level, and max_trials is {budget}",
            code="E602",
        )
    low, high = space.low[0], space.high[0]
    played: list[Trial] = []
    for n in options.levels:
        unit = _hypercube(n, 1, options.spread, rng)
        points = space.from_unit(unit) if not played else low + unit * (high - low)
        played += yield points
        low, high = low_cost_zone(played, options.margin, (low, high), (high - low) / n)
        low, high = max(low, space.low[0]), min(high, space.high[0])
    return Answer(best_of(played), bracket=(low, high))


def low_cost_zone(
    trials: list[Trial], margin: str, within: tuple[float, float], stratum: float
) -> tuple[float, float]:
    """The interval of one parameter where the cost is within `margin` of the best one.

    It goes out to the next scored trial on each side, because the cost crosses the threshold
    somewhere before it, and by one `stratum` of the last hypercube at least. Without a scored trial
    it stays `within`.

    Parameters
    ----------
    trials : list[Trial]
        Played trials of one parameter. Set in `calibration.methods.plans.lhs_zoom`.
    margin : str
        Distance from the best cost, a share such as `5%` or a length such as `25 m`. From
        `ZoomOptions.margin`.
    within : tuple[float, float]
        Interval kept when no trial has a score, on the scale of the search. Set in
        `calibration.methods.plans.lhs_zoom`.
    stratum : float
        Least distance taken beyond the outer points of the zone, on the scale of the search. Set in
        `calibration.methods.plans.lhs_zoom`.

    Returns
    -------
    low : float
        Lower end of the zone, on the scale of the search.
    high : float
        Upper end of the zone, on the scale of the search.
    """
    scored = sorted((t for t in trials if not t.failed), key=lambda t: t.point[0])
    if not scored:
        return within
    x = np.array([t.point[0] for t in scored])
    cost = np.array([t.cost for t in scored])
    allowed = parse_cost_margin(margin, label="margin")
    best = cost.min()
    margin_of_cost = allowed.value * (abs(best) if allowed.kind == "relative" else 1.0)
    threshold = best + margin_of_cost
    inside = np.flatnonzero(cost <= threshold)
    first, last = inside[0], inside[-1]
    before = x[first - 1] if first > 0 else x[first] - stratum
    after = x[last + 1] if last + 1 < x.size else x[last] + stratum
    return min(before, x[first] - stratum), max(after, x[last] + stratum)


# %% registry
METHODS = {
    "grid": Method(
        grid,
        GridOptions,
        trials=lambda space, options: math.prod(
            _grid_shape(space, options) or [options.auto_points] * space.size
        ),
        walks=False,
    ),
    "random_search": Method(random_search, walks=False),
    "lhs": Method(lhs, LhsOptions, walks=False),
    "lhs_zoom": Method(
        lhs_zoom,
        ZoomOptions,
        trials=lambda space, options: sum(options.levels),
        one_parameter=True,
        walks=False,
    ),
}
