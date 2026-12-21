"""MMS convergence helpers shared by the tests of this folder (v2 mms/conftest.py).

The Method of Manufactured Solutions verifies that a discretization converges
to its expected theoretical order: a manufactured exact solution is run on a
sequence of refinements and the L2 error is regressed against the grid spacing
in log-log space. The slope of that regression is the empirical order.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from flow_helpers import assert_metric_below  # noqa: E402


@dataclass(frozen=True)
class ConvergenceResult:
    """Outcome of an MMS refinement study."""

    refinements: tuple[float, ...]
    errors: tuple[float, ...]
    order: float

    def __post_init__(self) -> None:
        if len(self.refinements) != len(self.errors):
            raise ValueError("refinements and errors must have the same length")
        if len(self.refinements) < 2:
            raise ValueError("at least two refinements are required to estimate order")


def l2_error(numerical: np.ndarray, exact: np.ndarray, *, h: float) -> float:
    """Return the grid-weighted discrete L2 error ``sqrt(h * sum((u_h - u)^2))``."""
    diff = np.asarray(numerical, dtype=float) - np.asarray(exact, dtype=float)
    return float(np.sqrt(float(h) * np.sum(diff * diff)))


def estimate_convergence_order(refinements: Iterable[float], errors: Iterable[float]) -> float:
    """Return the empirical order ``p`` from a log-log regression ``log e = p log h + c``."""
    hs = np.asarray(list(refinements), dtype=float)
    es = np.asarray(list(errors), dtype=float)
    if np.any(hs <= 0.0) or np.any(es <= 0.0):
        raise ValueError("refinements and errors must be strictly positive for log-log fit")
    slope, _intercept = np.polyfit(np.log(hs), np.log(es), 1)
    return float(slope)


def run_mms_convergence(
    case_fn: Callable[[int], tuple[float, float]],
    refinements: Iterable[int],
) -> ConvergenceResult:
    """Run ``case_fn(N)`` for each requested ``N`` and summarize the refinement study."""
    refs: list[float] = []
    errs: list[float] = []
    for n in refinements:
        h, err = case_fn(int(n))
        refs.append(float(h))
        errs.append(float(err))
    order = estimate_convergence_order(refs, errs)
    return ConvergenceResult(refinements=tuple(refs), errors=tuple(errs), order=order)


def assert_order(result: ConvergenceResult, expected: float, half_width: float, label: str) -> None:
    """Assert ``|p - expected| < half_width``."""
    assert_metric_below(
        f"Distance of the observed order from {expected:g}",
        abs(result.order - expected),
        half_width,
    )
