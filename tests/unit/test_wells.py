"""Wells: the location and rate kernels, the option rows, and the oracle snapshots of the v2.

Expected numbers come from the v2 (`build_well_stress_period_data` on the same payloads) and
from the oracle `wel_0` keys of example_00 and regression_fast_mf6, compared after the 16-digit
cast of the package files.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.errors import ConfigError
from hydromodpy.model.column import Column
from hydromodpy.model.wells import TRAITS, WellOptions, build_wells, well_cell, well_rates
from hydromodpy.time import TimeOptions, axis_of
from tests.unit.test_boundaries import TOP, _grid_of, column, quads, r16, with_sides

ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases"
)


def well(**over) -> WellOptions:
    payload = {
        "enabled": True,
        "location": {"kind": "cell", "cell": [0, 0, 1]},
        "flux": -1.0,
    }
    payload.update(over)
    return WellOptions.model_validate(payload)


def time_axis(start="2003-01-01", end="2003-03-31", step=30, unit="day") -> object:
    return axis_of(
        TimeOptions.model_validate(
            {
                "start_datetime": start,
                "end_datetime": end,
                "step_value": step,
                "step_unit": unit,
            }
        ),
        steady=False,
    )


# -- the location ------------------------------------------------------------------------------------


def test_well_cell_from_a_cell_address():
    grid = with_sides(quads())
    layer, cell = well_cell(grid, column(), "W1", well())
    assert (layer, cell) == (0, 1)  # row 0, column 1 of a 2x3 grid


def test_well_cell_from_absolute_xy():
    grid = with_sides(quads())
    options = well(location={"kind": "absolute_xy", "x": 15.0, "y": 25.0})
    layer, cell = well_cell(grid, column(), "W1", options)
    assert (layer, cell) == (0, 1)


def test_well_cell_from_relative_xy_takes_the_box_of_the_vertices():
    grid = with_sides(quads())
    options = well(location={"kind": "relative_xy", "x_rel": 0.5, "y_rel": 0.5})
    layer, cell = well_cell(grid, column(), "W1", options)
    assert (layer, cell) == (1, 4)  # the middle cell is pass-through on layer 0


def test_well_layer_unset_takes_the_top_active_cell():
    grid = with_sides(quads())
    options = well(location={"kind": "absolute_xy", "layer": None, "x": 5.0, "y": 5.0})
    layer, cell = well_cell(grid, column(), "W1", options)
    assert (layer, cell) == (0, 3)  # x=5, y=5 lands in cell 3, active on its top layer


def test_well_cell_refusals():
    grid = with_sides(quads())
    with pytest.raises(ConfigError, match="outside the mesh domain"):
        well_cell(
            grid, column(), "W1", well(location={"kind": "absolute_xy", "x": 500.0, "y": 5.0})
        )
    with pytest.raises(ConfigError, match="layer 5 is outside the grid"):
        well_cell(grid, column(), "W1", well(location={"kind": "cell", "cell": [5, 0, 0]}))
    with pytest.raises(ConfigError, match="targets an inactive cell"):
        well_cell(
            grid, column(), "W1", well(location={"kind": "cell", "cell": [0, 1, 1]})
        )  # cell 4 is pass-through on layer 0
    with pytest.raises(ConfigError, match="row is outside the grid"):
        well_cell(grid, column(), "W1", well(location={"kind": "cell", "cell": [0, 9, 0]}))
    tri = quads()
    tri = type(tri)(**{**vars(tri), "shape": None})
    with pytest.raises(ConfigError, match="needs a regular grid"):
        well_cell(tri, column(), "W1", well())


# -- the rates ---------------------------------------------------------------------------------------


def test_well_rates_scalar_repeats():
    got = well_rates("W1", well(flux=-200.0, units="m3/day"), time_axis(), Path("."))
    assert np.array_equal(r16(got), r16(np.full(3, -200.0 / 86400.0)))


def test_well_rates_list_rules():
    t = time_axis()
    assert well_rates("W1", well(flux=[-1.0, -2.0, -3.0]), t, Path(".")).tolist() == [
        -1.0,
        -2.0,
        -3.0,
    ]
    assert well_rates("W1", well(flux=[-7.0]), t, Path(".")).tolist() == [-7.0] * 3
    one = time_axis(start="2003-01-01", end="2003-01-30", step=30, unit="day")
    assert well_rates("W1", well(flux=[-1.0, -2.0, -3.0]), one, Path(".")).tolist() == [-2.0]
    with pytest.raises(ConfigError, match="flux length \\(2\\) must be 1 or match nper \\(3\\)"):
        well_rates("W1", well(flux=[-1.0, -2.0]), t, Path("."))


def test_well_rates_forcing():
    options = well(
        flux=None,
        forcing={"kind": "constant", "value": "-1 m3/h"},
    )
    got = well_rates("W1", options, time_axis(), Path("."))
    assert np.array_equal(r16(got), r16(np.full(3, -1.0 / 3600.0)))


def test_build_wells_keeps_the_table_order_and_the_enabled():
    grid = with_sides(quads())
    wells = {
        "W2": well(location={"kind": "cell", "cell": [0, 0, 2]}, flux=-2.0),
        "off": well(enabled=False),
        "W1": well(flux=-1.0),
    }
    out = build_wells(wells, grid, column(), time_axis(), Path("."))
    assert [w.name for w in out] == ["W2", "W1"]
    assert out[0].cell == 2 and out[1].cell == 1
    assert out[0].rate.tolist() == [-2.0] * 3


def test_wells_trait():
    assert TRAITS["wells"][0] == "flow.sinks_sources"

    class SS:
        wells = {"W1": well()}

    assert TRAITS["wells"][1](SS()) is True

    class Empty:
        wells = {}

    assert TRAITS["wells"][1](Empty()) is False


# -- the oracle wells --------------------------------------------------------------------------------


def _oracle_wells(snap: Path):
    z = {k.replace("|", "/"): v for k, v in np.load(snap / "inputs.npz").items()}
    cfg = tomllib.loads((snap / "config.toml").read_text())
    grid = _grid_of(snap)
    idomain = z["mf6/gwf6/disv/idomain"].astype(np.int32)
    ground = z["hmp/ground/ground"]
    col = Column(ground=ground, top=ground, botm=z["mf6/gwf6/disv/botm"], idomain=idomain)
    tcfg = cfg["simulation"]["time"]
    time = axis_of(TimeOptions.model_validate(tcfg), steady=False)
    wells = {
        key: WellOptions.model_validate(value)
        for key, value in cfg["flow"]["sinks_sources"]["wells"].items()
    }
    nper = int(z["mf6/sim/tdis/perioddata/perlen"].size)
    policy = tcfg.get("coverage_policy", "error")
    return z, grid, col, wells, time, nper, policy, snap


@pytest.mark.parametrize(
    "snap",
    [
        ORACLE / "projects/example_00/aber_example_00",
        ORACLE / "projects/regression_fast_mf6/example_12_launcher_fast",
        ORACLE / "projects/lake_island/a6_lake_and_wall",
    ],
)
def test_oracle_wells(snap):
    if not (snap / "inputs.npz").exists():
        pytest.skip("oracle snapshot is missing")
    z, grid, col, wells, time, nper, policy, folder = _oracle_wells(snap)
    out = build_wells(wells, grid, col, time, folder, coverage_policy=policy)
    for kper in range(nper):
        key = f"mf6/gwf6/wel_0/stress_period_data/{kper}"
        if key + "/cellid" not in z:
            continue
        want_cells = z[key + "/cellid"]
        want_q = z[key + "/q"]
        got_cells = np.array([[w.layer, w.cell] for w in out], dtype=float)
        got_q = np.array([w.rate[kper] for w in out], dtype=float)
        assert np.array_equal(want_cells, got_cells)
        assert np.array_equal(r16(want_q), r16(got_q))
