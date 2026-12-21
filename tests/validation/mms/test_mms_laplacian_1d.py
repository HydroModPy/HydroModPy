"""MMS benchmark: 1D Laplacian steady-state with manufactured ``sin(pi x)`` solution.

Compared with: the manufactured solution `u(x) = sin(pi x)` and the expected
convergence order 2 of the centered stencil (v2 tests/TOLERANCES.md row 8,
band 0.2).

Scope: this file imports nothing from ``hydromodpy``. It verifies the order of
a stencil assembled inside the test, not the production assembly.
"""

from __future__ import annotations

import numpy as np
import pytest

from .conftest import assert_order, l2_error, run_mms_convergence


def _exact_solution(x: np.ndarray) -> np.ndarray:
    return np.sin(np.pi * x)


def _forcing(x: np.ndarray) -> np.ndarray:
    return (np.pi**2) * np.sin(np.pi * x)


def _solve_laplacian_1d(n_cells: int) -> tuple[np.ndarray, np.ndarray, float]:
    """Return ``(x, u_num, h)`` for the centered FD solution with Dirichlet 0/0."""
    if n_cells < 3:
        raise ValueError("n_cells must be >= 3 to estimate a convergence order")
    h = 1.0 / float(n_cells + 1)
    x_interior = np.linspace(h, 1.0 - h, n_cells)
    main = -2.0 * np.ones(n_cells) / (h * h)
    off = np.ones(n_cells - 1) / (h * h)
    a_mat = np.diag(main) + np.diag(off, 1) + np.diag(off, -1)
    rhs = -_forcing(x_interior)
    u_interior = np.linalg.solve(a_mat, rhs)
    x = np.concatenate(([0.0], x_interior, [1.0]))
    u_num = np.concatenate(([0.0], u_interior, [0.0]))
    return x, u_num, h


def _case(n_cells: int) -> tuple[float, float]:
    x, u_num, h = _solve_laplacian_1d(n_cells)
    err = l2_error(u_num, _exact_solution(x), h=h)
    return h, err


@pytest.mark.validation
@pytest.mark.analytical
@pytest.mark.steady
@pytest.mark.fast
def test_mms_laplacian_1d_converges_at_order_two() -> None:
    """Verify ``||u_h - u||_2 = O(h^2)`` for the centered-FD Laplacian."""
    result = run_mms_convergence(_case, refinements=(10, 20, 40, 80))

    errors = np.asarray(result.errors)
    assert np.all(np.diff(errors) < 0.0), (
        f"MMS errors should decrease under refinement, got {errors.tolist()}"
    )

    assert_order(result, 2.0, 0.2, "grid spacing h")  # row 8
