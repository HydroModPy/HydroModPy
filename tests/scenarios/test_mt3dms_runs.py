"""One end-to-end scenario: a small NWT island project with an MT3D-USGS transport.

The project is the synthetic island of `island_transient` (31 x 31, one layer, ocean and
drain boundaries, three monthly recharge periods), run with MODFLOW-NWT and followed by
`mt3dms`. The run must seal its folder with one
concentration slice per stress period under `concentration_no3` and the solute rows of
`mass_balance` beside the water ones.
"""

from __future__ import annotations

import numpy as np
import pytest

from hydromodpy.config.load import load
from hydromodpy.pipeline.run import run
from hydromodpy.platform import bin_dir, binary_name

PROJECT = """
[run]
name = "nwt_mt3dms_law"
start = 2003-01-01
end = 2003-03-31
step = "1 month"
regime = "transient"
first_period = "steady"
outside_record = "ignore"
keep_solver_files = true
precision = "exact"

[site]
name = "island"

[site.synthetic]
size = [610.0, 610.0]
cells = [31, 31]
corner = [0.0, 0.0]
shape = "radial_island"
base_elevation = -1.0
island_radius = 200.0
crest_elevation = 12.0

[data]
sea_level = { sources = [{ source = "constant", value = 0.0 }] }

[model]
bottom = -5.0
K = 5e-6
Sy = 0.1
Ss = 1e-5
drain = true
recharge = { values = [1.0, 4.0, 2.0], unit = "mm/day" }

[model.boundaries]
ocean = { level = "mean" }

[solver]
name = "modflow_nwt"

[transport.NO3]
solver = "mt3dms"
porosity = 0.2
recharge_concentration = [0.05, 0.1, 0.05]
disp_long = 2.0
"""


@pytest.mark.skipif(
    not all((bin_dir() / binary_name(stem)).is_file() for stem in ("mfnwt", "mt3dusgs")),
    reason="mfnwt or mt3dusgs binary is missing",
)
def test_the_nwt_mt3dms_project_runs_end_to_end(scratch):
    project = scratch / "project.toml"
    project.write_text(PROJECT)
    done = run(load(project))
    assert [n for n in done.dataset() if n.startswith("concentration_")] == ["concentration_no3"]
    conc = done.field("concentration_no3").values
    assert conc.shape == (3, 1, 31 * 31)  # one slice per stress period
    assert np.isfinite(conc).any() and (conc >= 0.0).all()
    # the recharge brought the solute in, so the field is not empty
    assert float(np.nanmax(conc)) > 0.0
    rows = done.table("mass_balance")
    solute = rows[rows["quantity"] == "NO3"]
    water = rows[rows["quantity"] == "water"]
    assert list(solute["timestep"]) == [0, 1, 2]
    assert len(water) == 3
    assert (solute["percent_error"].abs() <= 1.0e-3).all()
    assert done.status == "completed"
