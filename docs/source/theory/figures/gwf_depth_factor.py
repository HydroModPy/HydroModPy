"""The exponential depth factor, drawn by vertical_factor and layer_depths."""

import matplotlib.pyplot as plt
import numpy as np

from hydromodpy.model.layers import Layers, layer_proportions
from hydromodpy.model.profile import VerticalProfile, layer_depths, vertical_factor

H = 100.0
profile = VerticalProfile(depth=20.0)
floored = VerticalProfile(depth=20.0, min_factor=0.05)

# Layer interfaces of a four-layer growth column, as layer_proportions builds them.
props = layer_proportions(Layers(n=4, growth=2.0))
interfaces = np.vstack(
    [np.full((1, 1), H), (H - H * props).reshape(-1, 1)]
)  # ground, then the bases
centres = layer_depths(profile, interfaces).ravel()  # the middle of each layer
bottoms = H * props

d = np.linspace(0.0, H, 400)
fig, ax = plt.subplots(figsize=(6.4, 3.8))
for z in bottoms[:-1]:
    ax.axhline(z, color="C6", lw=0.6, ls=":")
ax.plot(vertical_factor(profile, d), d, color="C0", lw=1.6, label=r"$f_\mathrm{min}$ unset")
ax.plot(
    vertical_factor(floored, d), d, color="C1", lw=1.6, ls="--", label=r"$f_\mathrm{min} = 0.05$"
)
f_layers = vertical_factor(floored, centres)
ax.plot(f_layers, centres, "o", color="C1", ms=6, label="value of each layer")
for f, dj in zip(f_layers, centres, strict=True):
    ax.annotate(f"$f = {f:.2f}$", (f, dj), xytext=(8, 0), textcoords="offset points", va="center")
ax.set_ylim(H, 0)
ax.set_xlim(0, 1.05)
ax.set_xlabel(r"depth factor $f(d)$")
ax.set_ylabel(r"depth below the top $d$ (m)")
ax.set_title(r"$d_c = 20$ m; dotted lines: the interfaces of four growth layers", fontsize=10)
ax.legend(loc="lower right", frameon=False)
fig.tight_layout()
