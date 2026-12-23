"""The share of the inflow a cell releases at the surface, by depth of the water table.

Drawn by seepage_share on cells 10 m thick, so the share it returns is the factor
of eq-bq-partition itself.
"""

import matplotlib.pyplot as plt
import numpy as np

from hydromodpy.solvers.boussinesq.balance import Mesh, seepage_share
from hydromodpy.solvers.boussinesq.flow import Options

depth = np.linspace(0.0, 1.2, 1201)
mesh = Mesh(
    area=np.ones(depth.size),
    z_top=np.full(depth.size, 10.0),
    z_bot=np.zeros(depth.size),
    K=np.ones(depth.size),
    Sy=np.zeros(depth.size),
    ea=np.zeros(0, dtype=np.int64),
    eb=np.zeros(0, dtype=np.int64),
    length=np.zeros(0),
    dist=np.zeros(0),
)


def factor(depth_scale_m):
    """exp(-d / r) at the water-table depth d, for a release depth r."""
    return seepage_share(mesh, 10.0 - depth, depth_scale_m)[0]


default = Options().release_depth
marks = np.array([0.0, 0.05, 0.1, 0.2, 1.0])
fig, (lin, log) = plt.subplots(1, 2, figsize=(6.4, 3.4))
for ax in (lin, log):
    for depth_scale, style in [(0.02, ":"), (0.1, "-.")]:
        ax.plot(
            depth,
            factor(depth_scale),
            color="C6",
            ls=style,
            lw=1.0,
            label=rf"$\delta$ = {depth_scale:g} m",
        )
    ax.plot(
        depth,
        factor(default),
        color="C1",
        lw=2.0,
        label=rf"$\delta$ = {default:g} m, the default",
    )
    ax.plot(marks, np.interp(marks, depth, factor(default)), "o", color="C1", ms=5)
    ax.set_xlabel(r"depth of the water table $d_i$ (m)")
lin.set_ylabel(r"$s_i / \gamma_i = \exp(-d_i/\delta)$")
for d, f in zip(marks[1:4], np.interp(marks[1:4], depth, factor(default)), strict=True):
    lin.annotate(f"{f:.2g}", (d, f), xytext=(6, 4), textcoords="offset points", fontsize=8)
lin.set_xlim(0.0, 0.3)
lin.set_title("Near the surface", fontsize=10)
log.set_yscale("log")
log.set_ylim(1e-12, 2)
log.set_title("Down to 1.2 m, log scale", fontsize=10)
log.annotate(
    f"{factor(default)[1000]:.1g} at 1 m",
    (depth[1000], factor(default)[1000]),
    xytext=(-40, 12),
    textcoords="offset points",
    fontsize=8,
)
fig.tight_layout(rect=(0, 0.1, 1, 1))
handles, labels = log.get_legend_handles_labels()
fig.legend(handles, labels, loc="lower center", ncol=3, fontsize=8, frameon=False)
