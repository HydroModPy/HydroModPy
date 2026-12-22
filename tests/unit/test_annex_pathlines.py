"""The annex pathlines on runs with particles: lines, endpoints, filters, weights, RTD.

The strip of the PRT project is a flat aquifer 400 m by 100 m, 20 m thick, K = 1e-4 m/s,
fed by a uniform recharge of 1e-8 m/s and drained by a fixed head of 5 m on its east edge,
so the flow runs west to east and every particle leaves at the east column. PRT releases one
particle per cell of the domain. The MODPATH project is the same strip behind MODFLOW-NWT, with
two held columns, to show the functions serve both transports.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from hydromodpy.config.load import load
from hydromodpy.errors import NotFoundError, UsageError
from hydromodpy.grid import locate
from hydromodpy.pipeline.run import run
from hydromodpy.runs import open
from hydromodpy_annex import pathlines as pl

POROSITY = 0.2
RECHARGE_M_S = 1.0e-8
SECONDS_PER_YEAR = 365.25 * 86400.0

pytestmark = pytest.mark.xdist_group("annex-pathlines")  # one worker runs the two projects

PRT_PROJECT = """
[run]
name = "rtd_strip"
keep_solver_files = true
precision = "exact"

[site.synthetic]
size = [400.0, 100.0]
cells = [20, 5]
corner = [0.0, 0.0]
shape = "flat"
base_elevation = 20.0

[model]
thickness = 20.0
K = 0.0001
Sy = 0.2
initial = { head = "7.5 m" }
recharge = { value = 1.0e-8, unit = "m/s" }

[model.boundaries]
east = 5.0

[solver]
name = "modflow6"
complexity = "simple"

[transport.particles]
solver = "modflow6_prt"
porosity = 0.2
release = "domain"
stop_time = "30 years"
"""

MODPATH_PROJECT = """
[run]
name = "strip_modpath"
keep_solver_files = true
precision = "exact"

[site.synthetic]
size = [200.0, 50.0]
cells = [20, 5]
corner = [0.0, 0.0]
shape = "flat"
base_elevation = 20.0

[model]
thickness = 20.0
K = 1e-4
initial = { head = "17.5 m" }
recharge = { value = 1.0e-9, unit = "m/s" }

[model.boundaries]
west = "20 m"
east = "15 m"

[solver]
name = "modflow_nwt"
headtol = 1e-7
fluxtol = 1e-9

[transport.particles]
solver = "modpath"
porosity = 0.2
"""


def _play(scratch: Path, project: str) -> pl.Run:
    folder = scratch / project.split('name = "')[1].split('"')[0]
    file = folder / "project.toml"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(project)
    done = run(load(file))
    assert done.status == "completed"
    return open(done.path)


@pytest.fixture(scope="module")
def prt_run(tmp_path_factory) -> pl.Run:
    """The PRT strip, one particle per cell, run once for the module."""
    return _play(tmp_path_factory.mktemp("prt"), PRT_PROJECT)


@pytest.fixture(scope="module")
def modpath_run(tmp_path_factory) -> pl.Run:
    """The same strip behind MODFLOW-NWT and MODPATH 6, run once for the module."""
    return _play(tmp_path_factory.mktemp("modpath"), MODPATH_PROJECT)


def test_paths_gives_one_line_per_particle(prt_run):
    frame = pl.paths(prt_run)
    table = prt_run.table("particle_tracks")
    assert len(frame) == table["particle"].nunique() == 100  # one particle per cell
    assert set(frame["transport"]) == {"particles"}
    assert frame.geometry.geom_type.unique().tolist() == ["LineString"]
    assert frame.crs == prt_run.grid().crs
    # the travel time is the last recorded time minus the first one, per particle
    grouped = table.sort_values(["particle", "step"]).groupby("particle")["time"]
    assert np.allclose(frame["time_s"], (grouped.last() - grouped.first()).to_numpy())
    # the exit cell is the cell of the last recorded position
    last = table.sort_values(["particle", "step"]).groupby("particle").last()
    assert (frame["exit_cell"] == locate(prt_run.grid(), last[["x", "y"]].to_numpy())).all()
    assert (frame["exit_cell"] >= 0).all()  # every particle of the strip leaves east


def test_endpoints_give_the_two_ends_of_each_path(prt_run):
    frame = pl.paths(prt_run)
    end = pl.endpoints(prt_run, at="end")
    start = pl.endpoints(prt_run, at="start")
    assert len(end) == len(start) == len(frame)
    assert np.allclose(end.geometry.x, frame["exit_x"])
    assert np.allclose(start.geometry.x, frame["start_x"])
    assert (end["cell"] == frame["exit_cell"]).all()
    assert np.allclose(end["time_s"], frame["time_s"] + start["time_s"])


def test_the_weights_sum_to_the_recharge_released(prt_run):
    frame = pl.paths(prt_run)
    w = pl.weights(prt_run, frame)
    recharge = prt_run.field("budget_recharge").isel(time=0).sum("layer").values
    # each path carries the recharge of its entry cell, and together they carry the whole
    # recharge the run releases: R over the active cells, here 95 cells of 400 m2
    assert np.allclose(w.to_numpy(), recharge[frame["start_cell"].to_numpy()])
    assert w.sum() == pytest.approx(recharge.sum(), rel=1e-12)
    assert w.sum() == pytest.approx(RECHARGE_M_S * 95 * 400.0, rel=1e-9)


def test_the_mean_residence_time_is_porosity_volume_over_flux(prt_run):
    frame = pl.paths(prt_run)
    rtd = pl.residence_times(prt_run, frame, pl.weights(prt_run, frame))
    # the well-mixed store of the strip: tau = n * saturated volume / recharge flux
    water_table = prt_run.field("water_table_altitude").isel(time=-1).values
    bottom = prt_run.field("layer_bottom").values[-1]
    area = prt_run.field("cell_area").values
    pore_volume = POROSITY * np.sum(np.clip(water_table - bottom, 0.0, None) * area)
    flux = prt_run.field("budget_recharge").isel(time=0).sum("layer").values.sum()
    tau = pore_volume / flux
    # the particles sample the cells, so the mean sits within their spread of the law
    assert rtd.mean_s == pytest.approx(tau, rel=0.10)
    assert rtd.mean_s / SECONDS_PER_YEAR == pytest.approx(3.7, abs=0.4)


def test_the_residence_times_follow_the_exponential_law(prt_run):
    frame = pl.paths(prt_run)
    rtd = pl.residence_times(prt_run, frame, pl.weights(prt_run, frame))
    # an exponential RTD has its median at ln 2 of its mean, and its density integrates to 1
    assert rtd.quantile_s[0.5] / rtd.mean_s == pytest.approx(np.log(2.0), rel=0.05)
    assert np.trapezoid(rtd.density, rtd.bin_centre) == pytest.approx(1.0, rel=0.10)
    probabilities = sorted(rtd.quantile_s)
    assert all(
        rtd.quantile_s[a] < rtd.quantile_s[b] for a, b in zip(probabilities, probabilities[1:])
    )
    assert rtd.quantile_s[0.1] < rtd.mean_s < rtd.quantile_s[0.9]


class Seeping:
    """Three cells with 3 m3/s of recharge each. The drain takes back 0, 1 and 5 m3/s."""

    name = "seeping"

    def dataset(self):
        bounds = np.array([["2002-01-01", "2002-02-01"]], dtype="datetime64[s]")
        return xr.Dataset({"time_bounds": (("time", "nv"), bounds)})

    def fields(self):
        return pd.DataFrame({"field": ["budget_recharge", "budget_drain"]})

    def field(self, name):
        rate = {"budget_recharge": [3.0, 3.0, 3.0], "budget_drain": [0.0, -1.0, -5.0]}[name]
        return xr.DataArray([[rate]], dims=("time", "layer", "cell"))


def test_a_cell_that_seeps_hands_only_what_it_keeps():
    frame = pd.DataFrame({"particle": [4, 5, 8, 9], "start_cell": [0, 0, 1, 2]})
    w = pl.weights(Seeping(), frame)
    assert w.to_dict() == {4: 1.5, 5: 1.5, 8: 2.0, 9: 0.0}


def test_paths_that_carry_no_water_have_no_residence_time():
    frame = pd.DataFrame(
        {"particle": [1, 9], "start_cell": [0, 2], "time_s": [0.0, 10.0], "status": 5}
    )
    with pytest.raises(NotFoundError, match="there is no residence time"):
        pl.residence_times(Seeping(), frame)


def test_a_weight_is_read_by_the_number_of_its_particle():
    frame = pd.DataFrame(
        {"particle": [7, 9], "start_cell": [0, 1], "time_s": [10.0, 40.0], "status": 5}
    )
    w = pd.Series([1.0, 5.0, 3.0], index=[9, 2, 7])  # another order, and a path left out since
    assert pl.residence_times(Seeping(), frame, w).mean_s == pytest.approx(17.5)
    with pytest.raises(UsageError, match="no weight for the particle 9"):
        pl.residence_times(Seeping(), frame, w.drop(9))


def test_the_tracks_of_two_transports_are_not_mixed(prt_run, monkeypatch):
    one = prt_run.table("particle_tracks")
    both = pd.concat([one, one.assign(transport="other")])
    table = type(prt_run).table
    monkeypatch.setattr(
        type(prt_run),
        "table",
        lambda run, name: both if name == "particle_tracks" else table(run, name),
    )
    with pytest.raises(UsageError, match="name one with transport="):
        pl.paths(prt_run)
    assert len(pl.paths(prt_run, "other")) == one["particle"].nunique()


def test_filter_paths_applies_every_choice(prt_run):
    frame = pl.paths(prt_run)
    times = frame["time_s"].to_numpy()
    # by time: the particles of the held east column stop at once, the default drops them
    assert (times <= 0.0).sum() == 5
    assert len(pl.filter_paths(prt_run, frame, pl.PathFilters())) == 95
    # by seepage cell at the exit: the strip seeps nowhere, the filter keeps nothing
    assert len(pl.filter_paths(prt_run, frame, pl.PathFilters(seepage_exit=True))) == 0
    # by share: each of the 95 paths carries 1/95 of the flux, a share above 1/100 keeps them
    kept = pl.filter_paths(prt_run, frame, pl.PathFilters(min_share=0.01))
    assert len(kept) == 95
    # random subset with a seed: the same seed draws the same paths, twice
    draw = pl.PathFilters(n_random=10, seed=42)
    first = pl.filter_paths(prt_run, frame, draw)
    second = pl.filter_paths(prt_run, frame, draw)
    assert len(first) == 10
    assert (first["particle"].to_numpy() == second["particle"].to_numpy()).all()
    # the choices combine
    both = pl.filter_paths(prt_run, frame, pl.PathFilters(min_time_s=1.0, drop_same_cell=True))
    assert len(both) == 95


def test_the_functions_serve_a_modpath_run_too(modpath_run):
    frame = pl.paths(modpath_run)
    assert len(frame) == 90  # one particle per active cell, the two held columns excluded
    assert set(frame["transport"]) == {"particles"}
    assert (frame["time_s"] > 0.0).all()
    w = pl.weights(modpath_run, frame)
    recharge = modpath_run.field("budget_recharge").isel(time=0).sum("layer").values
    assert w.sum() == pytest.approx(recharge.sum(), rel=1e-12)
    end = pl.endpoints(modpath_run, at="end")
    assert (end["cell"] == frame["exit_cell"]).all()


def test_a_particle_still_in_the_aquifer_has_no_residence_time():
    frame = pd.DataFrame(
        {"particle": [1, 2], "start_cell": [0, 1], "time_s": [10.0, 9000.0], "status": [5, 10]}
    )
    assert pl.residence_times(Seeping(), frame).mean_s == pytest.approx(10.0)
