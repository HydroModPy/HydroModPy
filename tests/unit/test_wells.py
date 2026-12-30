"""Wells: the location and rate kernels and the build, with the volume law on the time axis.

A well takes one cell and one rate per period in m3/s, negative pumps (the WEL package of
MODFLOW 6). The volume pumped over the run is the sum of rate * period length, so a rate
series keeps its volume when the per-period rates pass through unchanged.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from hydromodpy.errors import ConfigError
from hydromodpy.model.column import Column
from hydromodpy.model.wells import (
    TRAITS,
    WellOptions,
    build_wells,
    warn_of_wells_on_a_fixed_head,
    well_cell,
    well_rates,
)
from hydromodpy.time import axis
from tests.unit.test_boundaries import column, quads, with_sides


def well(rate=-1.0, **place) -> WellOptions:
    """A well of row 0, column 1 unless a place is given."""
    return WellOptions.model_validate({"rate": rate} | (place or {"cell": [0, 1]}))


def time_axis(start="2003-01-01", end="2003-03-31", step=30, unit="day") -> object:
    return axis(start, end, step, unit)


# -- the location ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("place", "layer", "cell"),
    [
        pytest.param({"cell": [0, 1], "layer": 0}, 0, 1, id="row 0 column 1 of a 2x3 grid"),
        pytest.param({"at": [15.0, 25.0]}, 0, 1, id="a point"),
        pytest.param({"share": [0.5, 0.5]}, 1, 4, id="shares of the box, top layer pass-through"),
        pytest.param({"at": [5.0, 5.0]}, 0, 3, id="the top active layer when unset"),
        pytest.param({"at": [5.0, 5.0], "layer": 1}, 1, 3, id="a written layer"),
    ],
)
def test_the_cell_of_a_well(place, layer, cell):
    assert well_cell(with_sides(quads()), column(), "W1", well(**place)) == (layer, cell)


@pytest.mark.parametrize(
    ("place", "word"),
    [
        pytest.param({"at": [500.0, 5.0]}, "outside the mesh domain", id="point outside"),
        pytest.param({"cell": [0, 0], "layer": 5}, "outside 0..1", id="layer outside"),
        pytest.param({"cell": [1, 1], "layer": 0}, "targets an inactive cell", id="inactive"),
        pytest.param({"cell": [9, 0]}, "is outside the", id="row outside"),
    ],
)
def test_a_well_with_no_cell_is_refused(place, word):
    with pytest.raises(ConfigError, match=word):
        well_cell(with_sides(quads()), column(), "W1", well(**place))


def test_a_cell_address_needs_a_regular_mesh():
    with pytest.raises(ConfigError, match="needs a regular mesh"):
        well_cell(replace(with_sides(quads()), shape=None), column(), "W1", well())


# -- the rates ---------------------------------------------------------------------------------------


def test_one_rate_repeats_and_reads_its_unit():
    for written in ({"value": -200.0, "unit": "m3/day"}, "-200 m3/day"):
        got = well_rates("W1", well(written), time_axis(), Path("."))
        assert np.allclose(got, np.full(3, -200.0 / 86400.0))


def test_a_list_gives_one_rate_per_period():
    t = time_axis()
    assert well_rates("W1", well([-1.0, -2.0, -3.0]), t, Path(".")).tolist() == [-1.0, -2.0, -3.0]
    for rates in ([-7.0], [-1.0, -2.0]):
        with pytest.raises(ConfigError, match=f"{len(rates)} values for 3 periods"):
            well_rates("W1", well(rates), t, Path("."))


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
    from hydromodpy.time import lengths

    folder = tmp_path_factory.mktemp("well_volume")
    dates = np.arange(np.datetime64("2020-01-01"), np.datetime64("2020-01-13"))
    lines = ["date,value"] + [f"{d},{v}" for d, v in zip(dates, daily_rates, strict=True)]
    (folder / "series.csv").write_text("\n".join(lines) + "\n")
    t = axis("2020-01-01", "2020-01-12", step_days, "day")
    options = well({"path": "series.csv", "unit": "m3/day"})
    rates = well_rates("W1", options, t, folder)
    volume = float(np.sum(rates * lengths(t)))
    assert volume == pytest.approx(float(np.sum(daily_rates)), rel=1e-12, abs=1e-12)


def test_build_wells_keeps_the_table_order():
    grid = with_sides(quads())
    wells = {"W2": well(-2.0, cell=[0, 2]), "W1": well()}
    out = build_wells(wells, grid, column(), time_axis(), Path("."))
    assert [w.name for w in out] == ["W2", "W1"]
    assert out[0].cell == 2 and out[1].cell == 1
    assert out[0].rate.tolist() == [-2.0] * 3


def test_wells_trait():
    key, has = TRAITS["wells"]
    assert key == "model.wells"
    assert has({"W1": well()}) is True
    assert has({}) is False


def test_a_well_on_a_fixed_head_is_said(recwarn):
    wells = build_wells({"W1": well(cell=[0, 1])}, with_sides(quads()), column(), time_axis(), ".")
    here = (int(wells[0].layer), int(wells[0].cell))
    warn_of_wells_on_a_fixed_head(wells, {(here[0], here[1] + 1)})
    assert not recwarn.list
    with pytest.warns(UserWarning, match="W1: the head of the cell is held"):
        warn_of_wells_on_a_fixed_head(wells, {here})
