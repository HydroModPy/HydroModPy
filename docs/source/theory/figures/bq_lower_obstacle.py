"""The lower obstacle on one cell; the residual is assemble's, q_dry = 0.008 m/s."""

import matplotlib.pyplot as plt
import numpy as np
from hydromodpy.solvers._boussinesq_jacobian import Mesh, Step, assemble

mesh = Mesh(
    area=np.array([1.0]),
    z_top=np.array([2.0]),
    z_bot=np.array([0.0]),
    K=np.array([1.0]),
    Sy=np.array([0.2]),
    ea=np.zeros(0, dtype=np.int64),
    eb=np.zeros(0, dtype=np.int64),
    length=np.zeros(0),
    dist=np.zeros(0),
)
H_OLD, DT, WELL, Q_DRY = 0.1, 10.0, -0.01, 0.008


def residual(h, q_dry=0.0):
    """Residual of the cell at head h (m3/s), minus the dry deficit a*q_dry."""
    step = Step(
        recharge=np.array([0.0]),
        wells=np.array([WELL]),
        prescribed=np.array([np.nan]),
        drain=np.array([0.0]),
        dt=DT,
        head_prev=np.array([H_OLD]),
        radius=0.05,
    )
    asm = assemble(mesh, step, np.array([h]))
    return float(asm.solver_residual[0]) - mesh.area[0] * q_dry


h = np.linspace(-0.6, 0.4, 201)
fig, (balance, budget) = plt.subplots(
    1, 2, figsize=(6.4, 3.4), gridspec_kw={"width_ratios": [2.2, 1]}
)
balance.axvspan(-0.6, 0.0, color="C6", alpha=0.08, lw=0)
balance.axhline(0.0, color="C6", lw=0.8)
slope = 0.2 / DT
balance.plot(
    h, slope * (h - H_OLD) - WELL, color="C6", ls=":", lw=1.2, label="storage without a floor"
)
balance.plot(h, [residual(v) for v in h], color="C0", lw=2.0, label=r"$R(h)$, the code")
balance.plot(
    h[h >= 0],
    [residual(v, Q_DRY) for v in h if v >= 0],
    color="C1",
    lw=1.6,
    ls="--",
    label=r"$R - a\,q^\mathrm{dry}$",
)
balance.plot([H_OLD + WELL / slope], [0.0], "x", color="C6", ms=8)
balance.plot([0.0], [0.0], "o", color="C1", ms=6)
balance.annotate(
    "", (0.0, 0.0), (0.0, residual(0.0)), arrowprops={"arrowstyle": "<->", "color": "C1"}
)
balance.text(0.02, 0.5 * residual(0.0), r"$a\,q^\mathrm{dry}$", color="C1", va="center")
balance.set(xlabel=r"head $h$ (m), bottom at 0", ylabel=r"residual (m$^3$/s)", ylim=(-0.006, 0.016))
balance.legend(loc="upper left", bbox_to_anchor=(0.0, 0.9), fontsize=8, frameon=False)
balance.set_title("The balance has no admissible root", fontsize=10)

storage = residual(0.0) + WELL  # what the empty cell releases, negative
bottom = 0.0
for value, label, color in [
    (-storage, "from storage", "C5"),
    (Q_DRY, r"unmet: $a\,q^\mathrm{dry}$", "C1"),
]:
    budget.bar(0, value, bottom=bottom, color=color, width=0.6)
    budget.text(
        0, bottom + 0.5 * value, f"{label}\n{value:.3f}", ha="center", va="center", fontsize=8
    )
    bottom += value
budget.set_xticks([0], [f"well, {-WELL:g}"])
budget.set(xlim=(-0.6, 0.6), ylabel=r"pumped rate (m$^3$/s)")
budget.set_title("Where the well\nwater comes from", fontsize=10)
fig.tight_layout()
