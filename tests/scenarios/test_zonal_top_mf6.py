"""A TOML with `[model.top]` reaches the top of the MODFLOW 6 mesh."""

from __future__ import annotations

from pathlib import Path

import numpy as np

from hydromodpy.config.load import load
from hydromodpy.pipeline.prepare import prepare, solver_of
from hydromodpy.solvers import solve

PROJECT = Path(__file__).parent / "projects" / "demo_mf6.toml"
SECTION = """
[mesh]
cell_size = 200.0

[model.top]
statistic = "max"
channel = "none"
spike_guard = 0.0
"""


def test_the_disv_top_holds_the_highest_pixel_of_each_cell(scratch):
    import flopy

    (scratch / "project.toml").write_text(PROJECT.read_text() + SECTION)
    prepared = prepare(load(scratch / "project.toml"))
    site, grid = prepared.site, prepared.grid
    name, options = solver_of(prepared.project)
    sim = solve(prepared.model, name, options, prepared.call, build_only=True)

    gwf = flopy.mf6.MFSimulation.load(sim_ws=str(sim.folder), verbosity_level=0).get_model()
    disv = gwf.get_package("disv")
    top, bottom = np.ravel(disv.top.array), np.ravel(disv.botm.array)
    drains = gwf.get_package("drn").stress_period_data.get_data(0)
    x = site.xmin + (np.arange(site.dem.shape[1]) + 0.5) * site.dx
    y = site.ymax - (np.arange(site.dem.shape[0]) + 0.5) * site.dy
    highest = []
    for corners in grid.vertices[grid.cells]:
        (x0, y0), (x1, y1) = corners.min(axis=0), corners.max(axis=0)
        inside = np.ix_((y > y0) & (y < y1), (x > x0) & (x < x1))
        assert site.dem[inside].size >= 2
        highest.append(site.dem[inside].max())
    ground = np.array(highest)
    # the drains sit on the ground; the MODFLOW 6 top is raised to one thickness for all cells
    np.testing.assert_allclose(drains["elev"], ground[[cell for _, cell in drains["cellid"]]])
    assert len(drains) == ground.size
    np.testing.assert_allclose(top - bottom, np.full(top.size, (top - bottom)[0]))
    assert np.all(top >= ground - 1e-9)
    assert np.any(np.abs(top - ground) < 1e-9)
