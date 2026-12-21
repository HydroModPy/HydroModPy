"""A TOML with `sgrid.top_sampling` reaches the top of the MODFLOW 6 mesh."""

from __future__ import annotations

from pathlib import Path

import numpy as np

from hydromodpy.call import Call
from hydromodpy.config.load import load
from hydromodpy.pipeline.data import data_of
from hydromodpy.pipeline.mesh import mesh_of
from hydromodpy.pipeline.run import model_of, solver_of
from hydromodpy.pipeline.site import site_of
from hydromodpy.solvers import solve

PROJECT = Path(__file__).parent / "projects" / "demo_mf6.toml"
SECTION = """
[mesh]
cell_size = 200.0

[solver.modflow6.sgrid.top_sampling]
mode = "zonal"
hillslope_stat = "max"
channel_source = "none"
spike_guard_tol_m = 0.0
"""


def test_the_disv_top_holds_the_highest_pixel_of_each_cell(scratch):
    import flopy

    (scratch / "project.toml").write_text(PROJECT.read_text() + SECTION)
    config = load(scratch / "project.toml")
    call = Call.local(scratch)
    site = site_of(config.geographic, config.data, call)
    grid = mesh_of(config.mesh, config.geographic, site, call)
    name, options = solver_of(config)
    model = model_of(config, call, site, grid, name, options, data_of(config, site, call))
    sim = solve(model, name, options, call, build_only=True)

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
