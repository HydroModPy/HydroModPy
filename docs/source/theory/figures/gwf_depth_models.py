"""The bottom of the aquifer on one valley profile, drawn by bottom_of."""

import warnings

import matplotlib.pyplot as plt
import numpy as np

from hydromodpy.model.column import Bottom, ColumnOptions, Thickness, bottom_of

# One row of 25 m cells across a valley. The map kinds read a raster on the same
# grid, so no reprojection happens.
NCOL, DX = 81, 25.0
x = np.arange(NCOL) * DX
z_top = (100.0 + 0.03 * np.abs(x - 1000.0) + 4.0 * np.sin(x / 180.0))[None, :]
NODATA = -9999.0
H_MIN = 8.0
bump = np.exp(-(((x - 1000.0) / 280.0) ** 2))
elevation_raster = (70.0 + 36.0 * bump)[None, :]
thickness_raster = (32.0 - 31.0 * bump)[None, :]
cases = [
    ("thickness = 30 m", ColumnOptions(thickness=Thickness(value=30.0)), {}, None),
    ("bottom = 60 m", ColumnOptions(bottom=Bottom(value=60.0)), {}, None),
    (
        "bottom = map",
        ColumnOptions(bottom=Bottom(map="sub", min_thickness=H_MIN)),
        {"sub": elevation_raster},
        elevation_raster,
    ),
    (
        "thickness = map",
        ColumnOptions(thickness=Thickness(map="thick", min_thickness=H_MIN)),
        {"thick": thickness_raster},
        z_top - thickness_raster,
    ),
]

fig, axes = plt.subplots(2, 2, figsize=(6.4, 5.0), sharex=True, sharey=True)
with warnings.catch_warnings():
    warnings.simplefilter("ignore")  # the cap logs a count; the figure shows the cells
    for ax, (kind, options, maps, raw_bottom) in zip(axes.flat, cases, strict=True):
        z_bot = bottom_of(z_top, options, NODATA, maps)[0]
        ax.fill_between(x, z_bot, z_top[0], color="C5", alpha=0.35, lw=0)
        ax.plot(x, z_top[0], color="C6", lw=1.2)
        ax.plot(x, z_bot, color="C1", lw=1.8)
        if raw_bottom is not None:
            capped = raw_bottom[0] > z_top[0] - H_MIN
            ax.plot(x, raw_bottom[0], color="C6", lw=1.2, ls=":")
            ax.plot(x[capped], z_bot[capped], "o", color="C1", ms=3.5)
        ax.set_title(kind, fontsize=10, family="monospace")

handles = [
    plt.Line2D([], [], color="C6", lw=1.2),
    plt.Line2D([], [], color="C1", lw=1.8),
    plt.Line2D([], [], color="C6", lw=1.2, ls=":"),
    plt.Line2D([], [], color="C1", ls="", marker="o", ms=3.5),
]
labels = [
    r"top $z_\mathrm{top}$",
    r"bottom $z_\mathrm{bot}$",
    "raster bottom before the cap",
    r"cell lowered to $z_\mathrm{top} - H_\mathrm{min}$",
]
for ax in axes[1]:
    ax.set_xlabel("distance (m)")
for ax in axes[:, 0]:
    ax.set_ylabel("elevation (m)")
axes[0, 0].set_ylim(50, 140)
fig.tight_layout(rect=(0, 0.1, 1, 1))
fig.legend(handles, labels, loc="lower center", ncol=2, fontsize=9, frameon=False)
