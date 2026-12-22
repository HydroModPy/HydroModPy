"""The bisection: the value of one parameter where a signed misfit crosses zero.

For a misfit that keeps growing or keeps falling with the parameter, such as the gap between a
simulated and a mapped stream network when the conductivity moves. A first sweep of evenly spaced
points finds two neighbours of opposite signs, then the interval is cut in two until it is narrower
than `tolerance`. Each cut halves it, so K is known at 1 % after 15 trials from bounds four decades
apart, where the lowest cost of a simplex would stay between two steps of a misfit that moves cell
by cell.

It never looks outside the bounds. When the misfit has one sign over all of them, the answer is
outside, or the target cannot be reached, and the search says so with the values of both ends.
"""

from __future__ import annotations

import math
from fractions import Fraction

import numpy as np
from pydantic import Field

from hydromodpy.errors import CalibrationError
from hydromodpy.options import Options

from ..method import Answer, Ask, BudgetSpent, Method, Proposals, Trial
from ..parameters import Space

GUESSED_LEVELS = 3
"""Halvings played in advance when places are free: 1, 3 or 7 trials at once halve 1, 2 or 3 times."""

CUTS = (Fraction(1, 2), Fraction(1, 4), Fraction(3, 4), Fraction(1, 8))
"""Where the interval is cut. The next ones serve when the model fails at the ones before."""


class BisectionOptions(Options):
    """A sweep of the bounds, then halvings."""

    tolerance: float = Field(
        0.01,
        gt=0,
        description="Width of the bracket at which the search stops, relative on "
        "a log scale, else a share of the bounds",
    )
    sweep: int = Field(7, ge=2, description="Evenly spaced points that look for the change of sign")


def _wanted_width(space: Space, options: BisectionOptions) -> float:
    """The width where the halving stops, on the scale of the search."""
    if next(iter(space.parameters.values())).scale == "log":
        return math.log10(1.0 + options.tolerance)
    return options.tolerance * float(space.width[0])


def trials_needed(space: Space, options: BisectionOptions) -> int:
    """The sweep, the halvings of one of its intervals, and two trials for a sweep point that fails.

    Its interval is then twice as wide, and the middle of it is that very point.
    """
    step = float(space.width[0]) / (options.sweep - 1)
    return options.sweep + 2 + max(0, math.ceil(math.log2(step / _wanted_width(space, options))))


def bisection(
    space: Space, options: BisectionOptions, rng: np.random.Generator, budget: int
) -> Proposals:
    """Halve the interval where the signed misfit of the trials changes sign."""
    if budget < options.sweep:
        raise CalibrationError(
            f"the sweep plays {options.sweep} trials and max_trials is {budget}: raise it",
            code="E602",
        )
    swept = yield np.linspace(space.low, space.high, options.sweep)
    (low, high), says = _change_of_sign(space, swept)
    width = _wanted_width(space, options)
    settled = True
    try:
        while high.point[0] - low.point[0] > width and low.signed != 0.0:
            a, b = low.point[0], high.point[0]
            for cut in CUTS:
                (middle,) = yield Ask(
                    [[a + float(cut) * (b - a)]], _next_halvings(a, b) if cut == CUTS[0] else ()
                )
                if middle.signed is not None:
                    break
            else:
                settled = False
                says = "the model fails at every point tried inside the interval"
                break
            if middle.signed == 0.0:
                low = high = middle
            elif (middle.signed > 0) == (low.signed > 0):
                low = middle
            else:
                high = middle
    except BudgetSpent:
        settled = False
    ends = [end for end in (low, high) if not end.failed]
    nearest = min(ends, key=lambda end: abs(end.signed), default=None)
    bracket = (float(low.point[0]), float(high.point[0]))
    return Answer(nearest, bracket=bracket, settled=settled, says=says)


def _next_halvings(a: float, b: float) -> list[list[float]]:
    """The middles of the halves, then of the quarters: the points the next halvings may ask."""
    return [
        [a + (2 * k + 1) / 2**level * (b - a)]
        for level in range(2, GUESSED_LEVELS + 1)
        for k in range(2 ** (level - 1))
    ]


def _change_of_sign(space: Space, swept: list[Trial]) -> tuple[tuple[Trial, Trial], str]:
    """The two neighbours of opposite signs in a sweep, and what to say about it."""
    name = space.names[0]
    signed = [trial for trial in swept if trial.signed is not None]
    if not signed:
        errors = [t.error for t in swept if t.error] or ["the targets give no signed misfit"]
        raise CalibrationError(
            f"no trial of the sweep over {name} gave a signed misfit, the last one says: "
            f"{errors[-1]}",
            code="E602",
        )
    for trial in signed:
        if trial.signed == 0.0 and not trial.failed:
            return (trial, trial), ""
    crossings = [
        (a, b)
        for a, b in zip(signed[:-1], signed[1:], strict=True)
        if (a.signed > 0) != (b.signed > 0)
    ]
    if not crossings:
        first, last = signed[0], signed[-1]
        lost = len(swept) - len(signed)
        raise CalibrationError(
            f"the misfit is {first.signed:.4g} at {name} = {first.values[name]:.4g} and "
            f"{last.signed:.4g} at {last.values[name]:.4g}, one sign between the bounds"
            + (f" ({lost} trials failed)" if lost else "")
            + ": widen the bounds or check the target",
            code="E602",
        )
    says = ""
    if len(crossings) > 1:
        says = f"the misfit changes sign {len(crossings)} times, the narrowest interval is kept"
    return min(crossings, key=lambda pair: pair[1].point[0] - pair[0].point[0]), says


METHODS = {
    "bisection": Method(
        bisection, BisectionOptions, trials=trials_needed, one_parameter=True, signed=True
    )
}
