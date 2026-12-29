"""Refusals of [model.boundaries], [model] drain and [model.wells]: one input per row.

Each row gives the exception class, the code when the build raises it itself, and one word
naming the option at fault, so two refusals that share a code stay told apart. The options
rows are the Pydantic validators: the loader turns a ValidationError into ConfigError E101,
so those rows carry no code. The direct rows call the build functions, which raise
ConfigError, SolverError or ValueError themselves.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.model.boundaries import (
    BoundaryOptions,
    DrainOptions,
    FixedHead,
    GeneralHead,
    build_boundaries,
    check_heads_above_bottom,
)
from hydromodpy.model.options import ModelOptions
from hydromodpy.model.wells import WellOptions, well_cell, well_rates
from hydromodpy.time import axis
from tests.unit.test_boundaries import column, k, quads, with_sides


def bc(**table) -> BoundaryOptions:
    return BoundaryOptions.model_validate(table)


def places(**boundaries) -> ModelOptions:
    return ModelOptions.model_validate({"boundaries": boundaries})


def drain(**table) -> DrainOptions:
    return DrainOptions.model_validate(table)


def well(**table) -> WellOptions:
    return WellOptions.model_validate({"cell": [0, 1], "rate": -1.0} | table)


def placed(**table) -> WellOptions:
    return WellOptions.model_validate({"rate": -1.0} | table)


OPTIONS = [
    pytest.param(lambda: bc(), ValidationError, None, "give a value", id="no_head"),
    pytest.param(
        lambda: bc(value=1.0, values=[1.0]), ValidationError, None, "keep one", id="two_ways"
    ),
    pytest.param(
        lambda: bc(level="mean", value=1.0), ValidationError, None, "keep one", id="level_and_value"
    ),
    pytest.param(lambda: bc(values=[]), ValidationError, None, "values", id="empty_list"),
    pytest.param(lambda: bc(values=[1.0, "a"]), ValidationError, None, "values", id="not_a_number"),
    pytest.param(lambda: bc(value=float("nan")), ValidationError, None, "finite", id="nan_head"),
    pytest.param(
        lambda: bc(value=1.0, unit="furlong"), ValidationError, None, "furlong", id="bad_unit"
    ),
    pytest.param(
        lambda: bc(value=1.0, unit="m3/s"), ValidationError, None, "m3/s", id="head_not_a_length"
    ),
    pytest.param(
        lambda: bc(value="2 m", unit="cm"), ValidationError, None, "takes no unit", id="two_units"
    ),
    pytest.param(
        lambda: bc(kind="ghb", value=1.0), ValidationError, None, "kind", id="unknown_key"
    ),
    pytest.param(
        lambda: places(lake={"value": 1.0}), ValidationError, None, "cells", id="unknown_place"
    ),
    pytest.param(
        lambda: places(ocean={"level": "mean", "cells": "west"}),
        ValidationError,
        None,
        "remove cells",
        id="cells_on_the_sea",
    ),
    pytest.param(
        lambda: places(west={"level": "mean"}),
        ValidationError,
        None,
        "is for ocean",
        id="level_on_a_side",
    ),
    pytest.param(
        lambda: drain(conductance=-1.0), ValidationError, None, ">= 0", id="negative_conductance"
    ),
    pytest.param(
        lambda: drain(conductance={"value": 1.0, "unit": "m"}),
        ValidationError,
        None,
        "conductance",
        id="drain_unit_not_a_conductance",
    ),
    pytest.param(
        lambda: drain(bed_thickness=0.0), ValidationError, None, "bed_thickness", id="no_bed"
    ),
    pytest.param(
        lambda: drain(band_depth=-1.0), ValidationError, None, "band_depth", id="negative_band"
    ),
    pytest.param(
        lambda: places(ocean={"value": 0.0, "conductance": 1e-4}),
        ValidationError,
        None,
        "remove conductance",
        id="ocean_conductance",
    ),
    pytest.param(
        lambda: places(stream={"value": 0.0, "cells": "stream", "conductance": 1e-4}),
        ValidationError,
        None,
        "write [model.streams]",
        id="stream_conductance",
    ),
    pytest.param(
        lambda: places(west={"value": 0.0, "conductance": 0.0}),
        ValidationError,
        None,
        "conductance",
        id="no_conductance",
    ),
    pytest.param(
        lambda: places(west={"value": 0.0, "conductance": "1e-4 m/s"}),
        ValidationError,
        None,
        "conductance",
        id="conductance_unit",
    ),
    # wells
    pytest.param(
        lambda: placed(),
        ValidationError,
        None,
        "needs at or cell or share",
        id="well_without_place",
    ),
    pytest.param(
        lambda: placed(cell=[0, 1], at=[1.0, 1.0]),
        ValidationError,
        None,
        "keep one",
        id="well_two_places",
    ),
    pytest.param(
        lambda: WellOptions.model_validate({"cell": [0, 1]}),
        ValidationError,
        None,
        "rate",
        id="well_without_rate",
    ),
    pytest.param(lambda: well(rate=float("nan")), ValidationError, None, "finite", id="rate_nan"),
    pytest.param(
        lambda: well(rate={"value": 1.0, "unit": "m"}),
        ValidationError,
        None,
        "rate",
        id="rate_unit",
    ),
    pytest.param(lambda: placed(cell=[0, 0, 0]), ValidationError, None, "cell", id="cell_of_three"),
    pytest.param(lambda: placed(cell=[-1, 0]), ValidationError, None, "cell", id="cell_negative"),
    pytest.param(
        lambda: placed(cell=[0.5, 0]), ValidationError, None, "cell", id="cell_not_integer"
    ),
    pytest.param(
        lambda: placed(share=[1.5, 0.5]), ValidationError, None, "share", id="share_outside"
    ),
    pytest.param(
        lambda: placed(at=[float("nan"), 0.0]), ValidationError, None, "finite", id="point_nan"
    ),
]


@pytest.mark.parametrize(("build", "error", "code", "word"), OPTIONS)
def test_an_options_refusal(build, error, code, word):
    with pytest.raises(error) as raised:
        build()
    assert word in str(raised.value)


def _axis() -> object:
    return axis("2003-01-01", "2003-03-31", 30, "day")


def _one_period_axis() -> object:
    return axis("2003-01-01", "2003-01-30", 30, "day")


def _unstructured():
    from dataclasses import replace

    return replace(with_sides(quads()), shape=None)


def _build(boundaries, **more):
    return build_boundaries(
        boundaries, with_sides(quads()), np.arange(6.0), k(), column=column(), **more
    )


DIRECT = [
    pytest.param(
        lambda: well_cell(with_sides(quads()), column(), "W1", placed(at=[500.0, 5.0])),
        ConfigError,
        "E101",
        "outside the mesh domain",
        id="well_outside_the_mesh",
    ),
    pytest.param(
        lambda: well_cell(with_sides(quads()), column(), "W1", well(layer=7)),
        ConfigError,
        "E101",
        "layer",
        id="well_layer_outside",
    ),
    pytest.param(
        lambda: well_cell(with_sides(quads()), column(), "W1", well(cell=[1, 1], layer=0)),
        ConfigError,
        "E101",
        "inactive",
        id="well_inactive_cell",
    ),
    pytest.param(
        lambda: well_cell(_unstructured(), column(), "W1", well()),
        ConfigError,
        "E101",
        "regular",
        id="well_cell_on_an_unstructured_mesh",
    ),
    pytest.param(
        lambda: well_rates("W1", well(rate=[-1.0, -2.0]), _axis(), Path(".")),
        ConfigError,
        "E101",
        "model.wells.W1.rate",
        id="rate_length",
    ),
    pytest.param(
        lambda: _build({"ocean": bc(values=[1.0, 2.0])}, time=_one_period_axis()),
        ConfigError,
        "E101",
        "model.boundaries.ocean",
        id="heads_length",
    ),
    pytest.param(
        lambda: _build({"ocean": bc(level="mean")}),
        ConfigError,
        "E101",
        "sea_level",
        id="mean_level_without_a_record",
    ),
    pytest.param(
        lambda: _build({"channel": bc(value=1.0, cells="nowhere")}),
        ConfigError,
        "E101",
        "nowhere",
        id="cells_match_nothing",
    ),
    pytest.param(
        lambda: _build({"channel": bc(value=1.0, cells="stream")}),
        ConfigError,
        "E101",
        "stream",
        id="no_river_on_the_mesh",
    ),
]


@pytest.mark.parametrize(("build", "error", "code", "word"), DIRECT)
def test_a_direct_refusal(build, error, code, word):
    with pytest.raises(error) as raised:
        build()
    if code is not None:
        assert raised.value.code == code
    assert word in str(raised.value)


@pytest.mark.parametrize(
    "head",
    [
        FixedHead("west", "west", np.array([0]), np.array([0]), np.array([[1.0]])),
        GeneralHead("west", np.array([0]), np.array([0]), np.array([[1.0]]), np.array([1e-4])),
    ],
)
def test_heads_below_the_bottom_refusal(head):
    heads = (head,)
    with pytest.raises(SolverError) as raised:
        check_heads_above_bottom(with_sides(quads()), column(), heads)
    assert raised.value.code == "E405"
    assert "model.boundaries.west" in str(raised.value) and "bottom" in str(raised.value)
