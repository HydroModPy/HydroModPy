"""Refusals of [flow.bc] and [flow.sinks_sources.wells]: one input per row, its error class, code and sentence.

The options rows are the Pydantic validators (the loader turns them into ConfigError E101, so
the row gives the ValueError text and no code). The direct rows call the build functions, which
raise ConfigError or SolverError themselves.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.model.boundaries import BoundaryOptions, DrainRule, build_boundaries, drain_rows
from hydromodpy.model.wells import WellOptions, well_cell, well_rates
from hydromodpy.time import TimeOptions, axis_of
from tests.unit.test_boundaries import column, k, quads, with_sides


def bc(**over) -> BoundaryOptions:
    payload = {"enabled": True, "id": "ocean", "value": 0.0}
    payload.update(over)
    return BoundaryOptions.model_validate(payload)


def well(**over) -> WellOptions:
    payload = {"enabled": True, "location": {"kind": "cell", "cell": [0, 0, 1]}, "flux": -1.0}
    payload.update(over)
    return WellOptions.model_validate(payload)


OPTIONS = [
    pytest.param(
        lambda: bc(id="lake"),
        ValidationError,
        None,
        "flow.bc names the boundary 'lake'",
        id="unknown_id",
    ),
    pytest.param(
        lambda: bc(id="dirichlet"),
        ValidationError,
        None,
        "[flow.bc.dirichlet.<id>] is no longer supported",
        id="legacy_family_key",
    ),
    pytest.param(
        lambda: bc(kind="ghb"),
        ValidationError,
        None,
        "kind must be one of: dirichlet, drain",
        id="unknown_kind",
    ),
    pytest.param(
        lambda: bc(id="drainage", kind="dirichlet", value=1.0),
        ValidationError,
        None,
        "not interchangeable",
        id="kind_crossing_families",
    ),
    pytest.param(
        lambda: bc(value=True),
        TypeError,
        None,
        "boundary.value must be numeric or a list of numeric values",
        id="value_bool",
    ),
    pytest.param(
        lambda: bc(value=[]),
        ValidationError,
        None,
        "boundary.value list cannot be empty",
        id="value_empty_list",
    ),
    pytest.param(
        lambda: bc(value=[1.0, "2"]),
        TypeError,
        None,
        "boundary.value[1] must be numeric",
        id="value_item_not_numeric",
    ),
    pytest.param(
        lambda: bc(units="furlong"),
        ValidationError,
        None,
        "Unsupported length unit 'furlong'.",
        id="bad_unit",
    ),
    pytest.param(
        lambda: bc(id="drainage", units="m"),
        ValidationError,
        None,
        "Unsupported hydraulic-conductance unit 'm'.",
        id="drain_unit_not_a_conductance",
    ),
    pytest.param(
        lambda: bc(value="2 m", units="cm"),
        ValidationError,
        None,
        "carries its own unit and units = 'cm' names another",
        id="value_unit_conflicts_with_units",
    ),
    pytest.param(
        lambda: bc(application_domain=""),
        ValidationError,
        None,
        "application_domain cannot be empty",
        id="empty_domain",
    ),
    pytest.param(
        lambda: bc(application_domain="bottom"),
        ValidationError,
        None,
        "contains an invalid value: bottom",
        id="invalid_domain",
    ),
    pytest.param(
        lambda: bc(id="west_side", application_domain="top"),
        ValidationError,
        None,
        "does not match inferred domain 'west side' for key 'west_side'",
        id="dirichlet_domain_mismatch",
    ),
    pytest.param(
        lambda: bc(id="drainage", application_domain="west side", value=1.0),
        ValidationError,
        None,
        "but a 'drainage' boundary applies on 'top'",
        id="drain_domain_mismatch",
    ),
    pytest.param(
        lambda: bc(value=1.0, forcing={"kind": "constant", "value": 2.0}),
        ValidationError,
        None,
        "value and flow.bc.ocean.forcing are mutually exclusive",
        id="value_and_forcing",
    ),
    pytest.param(
        lambda: bc(value=None, forcing={"kind": "constant", "value": 2.0}, data_value=True),
        ValidationError,
        None,
        "forcing cannot be combined with data_value=True",
        id="forcing_with_data_value",
    ),
    pytest.param(
        lambda: bc(id="drainage", value=None, forcing={"kind": "constant", "value": 2.0}),
        ValidationError,
        None,
        "forcing is only supported for Dirichlet boundaries",
        id="forcing_on_a_drain",
    ),
    pytest.param(
        lambda: bc(
            value=None, units="cm", forcing={"kind": "constant", "value": 2.0, "units": "mm"}
        ),
        ValidationError,
        None,
        "units conflicts with flow.bc.ocean.forcing.units",
        id="units_conflict_with_forcing_units",
    ),
    pytest.param(
        lambda: bc(
            value=None, units="m", forcing={"kind": "constant", "value": 2.0, "units": "m3/s"}
        ),
        ValidationError,
        None,
        "must be compatible with meters",
        id="forcing_unit_not_a_length",
    ),
    # wells
    pytest.param(
        lambda: well(flux=None, forcing=None),
        ValidationError,
        None,
        "well requires either flux or forcing",
        id="well_without_rate",
    ),
    pytest.param(
        lambda: well(flux=-1.0, forcing={"kind": "constant", "value": -2.0}),
        ValidationError,
        None,
        "well.flux and well.forcing are mutually exclusive",
        id="well_flux_and_forcing",
    ),
    pytest.param(
        lambda: well(flux=float("nan")),
        ValidationError,
        None,
        "well.flux must contain only finite values",
        id="well_flux_nan",
    ),
    pytest.param(
        lambda: well(flux=[]),
        ValidationError,
        None,
        "well.flux list cannot be empty",
        id="well_flux_empty",
    ),
    pytest.param(
        lambda: well(flux=[1.0, True]),
        TypeError,
        None,
        "well.flux[1] must be numeric",
        id="well_flux_item_bool",
    ),
    pytest.param(
        lambda: well(units="m"),
        ValidationError,
        None,
        "well.units must be compatible with m3/s",
        id="well_unit_not_a_discharge",
    ),
    pytest.param(
        lambda: well(
            flux=None, units="m3/day", forcing={"kind": "constant", "value": 1.0, "units": "l/s"}
        ),
        ValidationError,
        None,
        "Write the unit once: on the well, or on the forcing",
        id="well_units_conflict_with_forcing",
    ),
    pytest.param(
        lambda: well(location={"kind": "cell", "cell": [0, 0]}),
        ValidationError,
        None,
        "well.cell must contain exactly 3 values",
        id="well_cell_two_values",
    ),
    pytest.param(
        lambda: well(location={"kind": "cell", "cell": [0, -1, 0]}),
        ValidationError,
        None,
        "well.cell.row must be >= 0",
        id="well_cell_negative",
    ),
    pytest.param(
        lambda: well(location={"kind": "cell", "cell": [0.5, 0, 0]}),
        TypeError,
        None,
        "well.cell.lay must be an integer",
        id="well_cell_not_an_integer",
    ),
    pytest.param(
        lambda: well(location={"kind": "cell", "cell": {"lay": 0, "row": 0}}),
        ValidationError,
        None,
        "well.cell mapping must define lay, row, and col",
        id="well_cell_mapping_incomplete",
    ),
    pytest.param(
        lambda: well(location={"kind": "relative_xy", "x_rel": 1.5, "y_rel": 0.5}),
        ValidationError,
        None,
        "well relative coordinates must be within [0, 1]",
        id="well_relative_out_of_range",
    ),
    pytest.param(
        lambda: well(location={"kind": "absolute_xy", "x": float("nan"), "y": 0.0}),
        ValidationError,
        None,
        "well absolute coordinates must be finite",
        id="well_xy_nan",
    ),
    pytest.param(
        lambda: well(location={"kind": "absolute_xy", "x": 1.0, "y": 0.0, "cell": [0, 0, 0]}),
        ValidationError,
        None,
        "well location kind 'absolute_xy' takes exactly",
        id="well_location_mixed_fields",
    ),
]


@pytest.mark.parametrize(("build", "error", "code", "start"), OPTIONS)
def test_an_options_refusal(build, error, code, start):
    with pytest.raises(error) as raised:
        build()
    assert start in str(raised.value)


def _axis() -> object:
    return axis_of(
        TimeOptions.model_validate(
            {
                "start_datetime": "2003-01-01",
                "end_datetime": "2003-03-31",
                "step_value": 30,
                "step_unit": "day",
            }
        ),
        steady=False,
    )


DIRECT = [
    pytest.param(
        lambda: well_cell(
            with_sides(quads()),
            column(),
            "W1",
            well(location={"kind": "absolute_xy", "x": 500.0, "y": 5.0}),
        ),
        ConfigError,
        "E101",
        "flow.sinks_sources.wells.W1 coordinates (500.0, 5.0) are outside the mesh domain.",
        id="well_outside_the_mesh",
    ),
    pytest.param(
        lambda: well_cell(
            with_sides(quads()), column(), "W1", well(location={"kind": "cell", "cell": [7, 0, 0]})
        ),
        ConfigError,
        "E101",
        "flow.sinks_sources.wells.W1 layer 7 is outside the grid: valid layers are 0..1 (0-based).",
        id="well_layer_outside",
    ),
    pytest.param(
        lambda: well_cell(
            with_sides(quads()), column(), "W1", well(location={"kind": "cell", "cell": [0, 1, 1]})
        ),
        ConfigError,
        "E101",
        "flow.sinks_sources.wells.W1 targets an inactive cell (layer 0, cell 4)",
        id="well_inactive_cell",
    ),
    pytest.param(
        lambda: well_cell(
            type("G", (), {})() if False else _unstructured(),
            column(),
            "W1",
            well(),
        ),
        ConfigError,
        "E101",
        "flow.sinks_sources.wells.W1.cell [lay, row, col] addressing needs a regular grid",
        id="well_cell_on_an_unstructured_mesh",
    ),
    pytest.param(
        lambda: well_rates("W1", well(flux=[-1.0, -2.0]), _axis(), Path(".")),
        ConfigError,
        "E101",
        "flow.sinks_sources.wells.W1.flux length (2) must be 1 or match nper (3).",
        id="well_flux_length",
    ),
    pytest.param(
        lambda: build_boundaries(
            {
                "stream": BoundaryOptions.model_validate(
                    {"enabled": True, "id": "stream", "value": 1.0, "support_label": "nowhere"}
                )
            },
            with_sides(quads()),
            np.arange(6.0),
            k(),
            column=column(),
        ),
        ConfigError,
        "E101",
        "flow.bc.stream.support_label='nowhere' did not match any runtime mesh support.",
        id="support_label_matches_nothing",
    ),
    pytest.param(
        lambda: build_boundaries(
            {
                "stream": BoundaryOptions.model_validate(
                    {"enabled": True, "id": "stream", "value": 1.0}
                )
            },
            with_sides(quads()),
            np.arange(6.0),
            k(),
            column=column(),
        ),
        ConfigError,
        "E101",
        "Boundary 'stream' is active but its selected runtime mesh support is empty.",
        id="stream_support_empty",
    ),
    pytest.param(
        lambda: drain_rows(
            with_sides(quads()),
            column(),
            k(),
            np.array([0.0]),
            DrainRule(sink_fill=True),
            np.zeros(6, bool),
            np.zeros(6, bool),
            np.zeros(6, bool),
            np.zeros(6, bool),
            None,
        ),
        ConfigError,
        "E101",
        "solver.sink_fill is on but no closed-depression mask was given to the drain build",
        id="sink_fill_without_a_mask",
    ),
    pytest.param(
        lambda: drain_rows(
            with_sides(quads()),
            column(),
            k(),
            np.array([0.0]),
            DrainRule(sink_fill=True),
            np.zeros(6, bool),
            np.zeros(6, bool),
            np.zeros(6, bool),
            np.zeros(6, bool),
            np.zeros(3, bool),
        ),
        ConfigError,
        "E101",
        "the sink mask holds 3 cells, the mesh 6.",
        id="sink_mask_size",
    ),
]


def _unstructured():
    grid = with_sides(quads())
    from dataclasses import replace

    return replace(grid, shape=None)


@pytest.mark.parametrize(("build", "error", "code", "start"), DIRECT)
def test_a_direct_refusal(build, error, code, start):
    with pytest.raises(error) as raised:
        build()
    assert raised.value.code == code
    assert str(raised.value).startswith(f"HMPY.{code}: " + start)


def test_heads_below_the_bottom_refusal():
    from hydromodpy.model.boundaries import FixedHead, check_heads_above_bottom

    heads = (FixedHead("west_side", "west", np.array([0]), np.array([0]), np.array([[1.0]])),)
    with pytest.raises(SolverError) as raised:
        check_heads_above_bottom(with_sides(quads()), column(), heads)
    assert raised.value.code == "E405"
    assert str(raised.value).startswith(
        "HMPY.E405: A constant head is below the bottom of its cell, and the solver stops on it."
    )
