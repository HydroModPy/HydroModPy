"""A zone map sampled by the cells, and the mean the property mapping takes."""

import matplotlib.pyplot as plt
import numpy as np

from hydromodpy.grid import Grid
from hydromodpy.mesh.regular import quad_grid
from hydromodpy.model.column import Column
from hydromodpy.model.properties import PropertyValue, map_properties
from hydromodpy.model import supports

V_A, V_B, N_S = 1e-5, 1e-7, 8  # N_S: the default of [model.zones.<name>] samples
vertices, cells = quad_grid(3, 3, 1.0 / 3.0, 1.0 / 3.0, 0.0, 1.0)  # 3 x 3 over the unit square
mesh = Grid(
    vertices=vertices,
    cells=cells,
    centres=vertices[cells].mean(axis=1),
    engine="regular",
    shape=(3, 3),
    crs="EPSG:2154",
)
bands = supports.build_support("bands", supports.ZoneOptions(x=[0.5], names=["A", "B"]), (0.0, 0.0, 1.0, 1.0))
F_A = supports.zone_fractions(mesh, bands).values[:, 0]
column = Column(
    ground=np.ones(9),
    top=np.ones(9),
    botm=np.zeros((1, 9)),
    idomain=np.ones((1, 9), dtype=np.int32),
)
mapped = map_properties(
    {"K": PropertyValue(zones="bands", values={"A": V_A, "B": V_B})},
    mesh,
    column,
    supports={"bands": bands},
)
u_c = mapped["K"][0]
index, xs, ys = supports.grid_points(mesh, np.arange(9), N_S)
zone = supports.zone_locator(bands)(xs, ys)

fig, (plan, means) = plt.subplots(1, 2, figsize=(6.4, 3.3), gridspec_kw={"width_ratios": [1, 1.25]})
plan.fill([0, 0.5, 0.5, 0], [0, 0, 1, 1], fc=("C5", 0.3), lw=0)
plan.fill([0.5, 1, 1, 0.5], [0, 0, 1, 1], fc=("C4", 0.3), lw=0)
for cell in range(9):
    plan.fill(*vertices[cells[cell]].T, fc="none", ec="C6", lw=1.0)
    in_a = zone[index == cell] == 0
    plan.plot(xs[index == cell][in_a], ys[index == cell][in_a], ".", color="C0", ms=2)
    plan.plot(xs[index == cell][~in_a], ys[index == cell][~in_a], ".", color="C1", ms=2)
plan.plot([0.5, 0.5], [0.0, 1.0], color="C6", lw=2.0)
plan.text(0.25, 1.04, "zone A", ha="center", fontsize=9)
plan.text(0.75, 1.04, "zone B", ha="center", fontsize=9)
plan.set(xlim=(-0.05, 1.02), ylim=(-0.05, 1.12), aspect="equal", xticks=[], yticks=[])

share = np.linspace(0.0, 1.0, 201)
means.semilogy(
    share, share * V_A + (1 - share) * V_B, color="C0", lw=2.0, label="arithmetic, the code"
)
means.semilogy(
    share,
    1 / (share / V_A + (1 - share) / V_B),
    color="C6",
    lw=1.2,
    ls="--",
    label="harmonic, flow across",
)
means.plot(F_A, u_c, "o", color="C0", ms=6, label=r"$u_c$ of the nine cells")
middle = float(u_c[np.argmin(np.abs(F_A - 0.5))])
harmonic = 1 / (0.5 / V_A + 0.5 / V_B)
means.plot(0.5, harmonic, "o", mfc="white", mec="C6", ms=6)
means.annotate(
    f"{middle:.3g} m/s", (0.5, middle), xytext=(6, -14), textcoords="offset points", fontsize=9
)
means.annotate(
    f"{harmonic:.3g} m/s", (0.5, harmonic), xytext=(8, -12), textcoords="offset points", fontsize=9
)
means.set_xlabel(r"share of zone A in the cell, $F_{c,A}$")
means.set_ylabel(r"$K$ of the cell (m/s)")
means.legend(loc="center right", fontsize=8, frameon=False)
fig.tight_layout()
