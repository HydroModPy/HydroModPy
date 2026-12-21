"""Wells: the location and rate kernels and the build, with the volume law on the time axis.

A well takes one cell and one rate per period in m3/s, negative pumps (the WEL package of
MODFLOW 6). The volume pumped over the run is the sum of rate * period length, so a rate
series keeps its volume when the per-period rates pass through unchanged.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from hydromodpy.errors import ConfigError
from hydromodpy.model.column import Column
from hydromodpy.model.wells import TRAITS, WellOptions, build_wells, well_cell, well_rates
from hydromodpy.time import TimeOptions, axis_of
from tests.unit.test_boundaries import column, quads, with_sides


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
    layer, cell = well_cell(with_sides(quads()), column(), "W1", well())
    assert (layer, cell) == (0, 1)  # row 0, column 1 of a 2x3 grid


def test_well_cell_from_absolute_xy():
    options = well(location={"kind": "absolute_xy", "x": 15.0, "y": 25.0})
    layer, cell = well_cell(with_sides(quads()), column(), "W1", options)
    assert (layer, cell) == (0, 1)


def test_well_cell_from_relative_xy_takes_the_box_of_the_vertices():
    options = well(location={"kind": "relative_xy", "x_rel": 0.5, "y_rel": 0.5})
    layer, cell = well_cell(with_sides(quads()), column(), "W1", options)
    assert (layer, cell) == (1, 4)  # the middle cell is pass-through on layer 0


def test_well_layer_unset_takes_the_top_active_cell():
    options = well(location={"kind": "absolute_xy", "layer": None, "x": 5.0, "y": 5.0})
    layer, cell = well_cell(with_sides(quads()), column(), "W1", options)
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
        well_cell(grid, column(), "W1", well(location={"kind": "cell", "cell": [0, 1, 1]}))
    with pytest.raises(ConfigError, match="row is outside the grid"):
        well_cell(grid, column(), "W1", well(location={"kind": "cell", "cell": [0, 9, 0]}))
    from dataclasses import replace

    with pytest.raises(ConfigError, match="needs a regular grid"):
        well_cell(replace(grid, shape=None), column(), "W1", well())


# -- the rates ---------------------------------------------------------------------------------------


def test_well_rates_scalar_repeats():
    got = well_rates("W1", well(flux=-200.0, units="m3/day"), time_axis(), Path("."))
    assert np.allclose(got, np.full(3, -200.0 / 86400.0))


def test_well_rates_list_rules():
    t = time_axis()
    assert well_rates("W1", well(flux=[-1.0, -2.0, -3.0]), t, Path(".")).tolist() == [
        -1.0,
        -2.0,
        -3.0,
    ]
    assert well_rates("W1", well(flux=[-7.0]), t, Path(".")).tolist() == [-7.0] * 3
    with pytest.raises(ConfigError, match="flux length"):
        well_rates("W1", well(flux=[-1.0, -2.0]), t, Path("."))
    # one period and a list of several fluxes is a length mismatch, not a rate to average
    one = time_axis(start="2003-01-01", end="2003-01-30", step=30, unit="day")
    with pytest.raises(ConfigError, match="flux length \\(3\\) must be 1 or match nper \\(1\\)"):
        well_rates("W1", well(flux=[-1.0, -2.0, -3.0]), one, Path("."))


def test_well_rates_forcing():
    options = well(flux=None, forcing={"kind": "constant", "value": "-1 m3/h"})
    got = well_rates("W1", options, time_axis(), Path("."))
    assert np.allclose(got, np.full(3, -1.0 / 3600.0))


@settings(max_examples=30, deadline=None)
@given(
    step_days=st.sampled_from([1, 2, 3, 4, 6, 12]),
    daily_rates=st.lists(
        st.floats(min_value=-100.0, max_value=100.0, allow_nan=False, allow_infinity=False),
        min_size=12,
        max_size=12,
    ),
)
def test_a_chronicle_finer_than_the_periods_keeps_its_volume(
    tmp_path_factory, step_days, daily_rates
):
    # a daily chronicle resampled onto wider periods keeps the volume of the run,
    # sum(rate * period length), equal to the volume of the chronicle itself
    from hydromodpy.time import axis, lengths

    folder = tmp_path_factory.mktemp("well_volume")
    dates = np.arange(np.datetime64("2020-01-01"), np.datetime64("2020-01-13"))
    lines = ["date,value"] + [f"{d},{v}" for d, v in zip(dates, daily_rates, strict=True)]
    (folder / "series.csv").write_text("\n".join(lines) + "\n")
    t = axis("2020-01-01", "2020-01-12", step_days, "day")
    options = well(flux=None, forcing={"kind": "csv", "path_file": "series.csv", "units": "m3/day"})
    rates = well_rates("W1", options, t, folder)
    volume = float(np.sum(rates * lengths(t)))
    assert volume == pytest.approx(float(np.sum(daily_rates)), rel=1e-12, abs=1e-12)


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
