"""The size field around a river, from build_size_field: plan view and profile."""

import matplotlib.pyplot as plt
import numpy as np
from shapely.geometry import LineString, Point

from hydromodpy.mesh.inputs import RasterGrid
from hydromodpy.mesh.sizing import OutsideCoarsening, SizeTerm, build_size_field

PIXEL, H0, RIVER, SLOPE = 5.0, 50.0, 10.0, 0.5


def grid(width, height):
    return RasterGrid(
        xmin=0.0,
        xmax=width,
        ymin=0.0,
        ymax=height,
        dx=PIXEL,
        dy=PIXEL,
        nrow=int(height / PIXEL),
        ncol=int(width / PIXEL),
        crs='LOCAL_CS["metres"]',
    )


fig, (plan, profile) = plt.subplots(
    1, 2, figsize=(6.4, 3.4), gridspec_kw={"width_ratios": [1.15, 1]}
)
catchment = Point(500.0, 400.0).buffer(330.0)
river = LineString([(230.0, 560.0), (420.0, 450.0), (560.0, 330.0), (760.0, 240.0)])
field = build_size_field(
    grid(1000.0, 800.0),
    h0=H0,
    h_floor=PIXEL,
    terms=[SizeTerm(name="rivers", region=river, size_m=RIVER, ramp_m=100.0)],
    outside=OutsideCoarsening(region=catchment, factor=2.0, transition_m=150.0),
    max_slope=SLOPE,
)
image = plan.imshow(
    field.values, extent=(0.0, 1000.0, 0.0, 800.0), cmap="viridis", vmin=0.0, vmax=2 * H0
)
plan.plot(*river.xy, color="w", lw=2.0)
plan.plot(*catchment.exterior.xy, color="C6", lw=1.0, ls="--")
plan.set(xticks=[], yticks=[])
plan.set_frame_on(False)
plan.set_title(r"$\ell(\mathbf{x})$ in plan", fontsize=10)
fig.colorbar(image, ax=plan, fraction=0.046, pad=0.03).set_label("cell size (m)")

strip, line = grid(40.0, 400.0), LineString([(0.0, 397.5), (40.0, 397.5)])
for band, color, style in ((200.0, "C1", "-"), (100.0, "C2", "--"), (20.0, "C3", "-.")):
    values = build_size_field(
        strip,
        h0=H0,
        h_floor=PIXEL,
        terms=[SizeTerm(name="rivers", region=line, size_m=RIVER, ramp_m=band)],
        outside=None,
        max_slope=SLOPE,
    ).values[:, 4]
    wanted = (H0 - RIVER) / band
    note = f"slope {wanted:.1f}" if wanted <= SLOPE else f"slope {wanted:.0f}, held at {SLOPE}"
    profile.plot(
        np.arange(values.size) * PIXEL,
        values,
        color=color,
        ls=style,
        lw=1.8,
        label=f"band {band:.0f} m: {note}",
    )
profile.axhline(H0, color="C6", lw=0.8, ls=":", label=r"$\ell_g$")
profile.axhline(PIXEL, color="C6", lw=0.8, ls=":", label=r"DEM pixel $\Delta$")
profile.set(
    xlim=(0.0, 300.0),
    ylim=(0.0, H0 + 22.0),
    xlabel=r"distance to the river $\xi$ (m)",
    ylabel="cell size (m)",
)
profile.set_title(r"$\ell_s$ = 10 m, $\ell_g$ = 50 m", fontsize=10)
profile.legend(loc="upper left", fontsize=7.5, frameon=False)
fig.tight_layout()
