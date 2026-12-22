"""Head error at the end of a period against the number of time steps.

The column and its forcing are those of tests/validation/test_time_steps.py:
a water table of 10 m, a head step of 0.1 m at one end, one period of 12 h.
The step is small, so the case is close to linear. The backward Euler steps
below are the discrete equations of that linear case. No solver runs here.
"""

import matplotlib.pyplot as plt
import numpy as np
from scipy.linalg import solve_banded
from scipy.special import erfc

NCOL, DX, K, SY, THICKNESS = 40, 5.0, 1.0e-4, 0.1, 10.0
PERIOD, HEAD_STEP = 43200.0, 0.1
x = np.arange(NCOL) * DX
exact = HEAD_STEP * erfc(x / (2.0 * np.sqrt(K * THICKNESS / SY * PERIOD)))
conductance = K * THICKNESS / DX  # m2/s between two cells of width 1 m
storage = SY * DX  # m2 per cell


def end_of_period_rmse(nstp, tsmult=1.0):
    """Backward Euler over one period, the head of the two end cells imposed."""
    weights = tsmult ** np.arange(nstp, dtype=float)
    head = np.zeros(NCOL)
    head[0] = HEAD_STEP
    for dt in PERIOD * weights / weights.sum():
        bands = np.zeros((3, NCOL - 2))
        bands[0, 1:] = bands[2, :-1] = -conductance
        bands[1] = storage / dt + 2.0 * conductance
        rhs = storage / dt * head[1:-1]
        rhs[0] += conductance * HEAD_STEP
        head[1:-1] = solve_banded((1, 1), bands, rhs)
    return float(np.sqrt(np.mean((head - exact) ** 2)))


counts = np.array([1, 2, 3, 5, 10, 20, 30, 50])
rmse = np.array([end_of_period_rmse(int(n)) for n in counts])

fig, ax = plt.subplots(figsize=(6.4, 3.6))
ax.axhline(end_of_period_rmse(2000), color="C6", lw=1.0, ls=":", label="error of the 5 m cells")
ax.loglog(counts, rmse, "o-", color="C0", label="equal steps")
ax.plot(10, end_of_period_rmse(10, 2.0), "^", color="C1", ms=9, label="10 steps growing by 2")
ax.plot(10, end_of_period_rmse(10, 0.5), "v", color="C2", ms=6, label="10 steps shrinking by 2")
ax.set_xlabel(r"steps per period $n_\mathrm{sub}$")
ax.set_ylabel("head RMSE at the end of the period (m)")
ax.set_xticks(counts, [str(n) for n in counts])
ax.legend(loc="upper right", frameon=False, fontsize=9)
fig.tight_layout()
print({int(n): float(v) for n, v in zip(counts, rmse)}, end_of_period_rmse(10, 2.0))
