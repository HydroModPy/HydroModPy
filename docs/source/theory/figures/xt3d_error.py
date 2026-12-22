"""What the two-point flux drops on a skewed face, and what XT3D buys back.

The share comes from eq-xt3d-split; the trigger from NONORTHOGONALITY_LIMIT_DEG of
mesh/quality.py; the errors are the limits of the two runs of the validation case
patch_test_skewed_triangles, with XT3D and with the two-point flux only.
"""

import matplotlib.pyplot as plt
import numpy as np

from hydromodpy.mesh.quality import NONORTHOGONALITY_LIMIT_DEG
from validation_cases.cases.patch_test_skewed_triangles import LIMITS, LIMITS_TWO_POINT

with_xt3d = LIMITS["modflow6_irregular_tri"]
without = LIMITS_TWO_POINT["modflow6_irregular_tri"]

fig, (share, error) = plt.subplots(1, 2, figsize=(6.4, 3.4), gridspec_kw={"width_ratios": [1.4, 1]})
phi = np.linspace(0.0, 60.0, 241)
share.plot(phi, np.tan(np.deg2rad(phi)), color="C0", lw=2.0)
for angle in (15.0, 30.0, 45.0):
    value = np.tan(np.deg2rad(angle))
    share.plot(angle, value, "o", color="C0", ms=5)
    share.annotate(f"{value:.2f}", (angle, value), xytext=(-26, 4), textcoords="offset points")
share.axvline(NONORTHOGONALITY_LIMIT_DEG, color="C1", lw=1.2, ls="--")
share.text(NONORTHOGONALITY_LIMIT_DEG + 1, 1.5, "trigger\nangle", color="C1", fontsize=9)
share.set_xlabel(r"angle of the connection $\varphi_{nm}$ (degrees)")
share.set_ylabel(r"dropped share, $\tan\varphi_{nm}$")
share.set_title("Tangential gradient left out", fontsize=10)

labels = ["RMSE", "largest error"]
without_values = [without["rms_error"], without["max_error"]]
with_values = [with_xt3d["rms_error"], with_xt3d["max_error"]]
x = np.arange(2)
error.bar(
    x - 0.18, without_values, width=0.34, color="C6", alpha=0.6, label="two-point flux (XT3D off)"
)
error.bar(x + 0.18, with_values, width=0.34, color="C1", label="with XT3D")
for xi, a, b in zip(x, without_values, with_values, strict=True):
    error.text(xi - 0.18, a, f"{a:.3g}", ha="center", va="bottom", fontsize=8)
    error.text(xi + 0.18, b, f"{b:.3g}", ha="center", va="bottom", fontsize=8)
error.set_yscale("log")
error.set_ylim(1e-9, 5.0)
error.set_xticks(x, labels)
error.set_ylabel("head error, limit (m)")
error.grid(axis="x", visible=False)
error.set_title("Skewed triangles, patch test", fontsize=10)
error.legend(loc="upper left", fontsize=8, frameon=False)
fig.tight_layout()
