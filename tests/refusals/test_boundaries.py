"""Refusals of [flow.bc] and [flow.sinks_sources.wells]: one input per row.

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
    pytest.param(lambda: bc(id="lake"), ValidationError, None, "lake", id="unknown_id"),
    pytest.param(
        lambda: bc(id="dirichlet"), ValidationError, None, "dirichlet", id="legacy_family_key"
    ),
    pytest.param(lambda: bc(kind="ghb"), ValidationError, None, "kind", id="unknown_kind"),
    pytest.param(
        lambda: bc(id="drainage", kind="dirichlet", value=1.0),
        ValidationError,
        None,
        "kind",
        id="kind_crossing_families",
    ),
    pytest.param(lambda: bc(value=True), TypeError, None, "value", id="value_bool"),
    pytest.param(lambda: bc(value=[]), ValidationError, None, "value", id="value_empty_list"),
    pytest.param(
        lambda: bc(value=[1.0, "2"]), TypeError, None, "value", id="value_item_not_numeric"
    ),
    pytest.param(lambda: bc(units="furlong"), ValidationError, None, "unit", id="bad_unit"),
    pytest.param(
        lambda: bc(id="drainage", units="m"),
        ValidationError,
        None,
        "unit",
        id="drain_unit_not_a_conductance",
    ),
    pytest.param(
        lambda: bc(value="2 m", units="cm"),
        ValidationError,
        None,
        "units",
        id="value_unit_conflicts_with_units",
    ),
    pytest.param(
        lambda: bc(application_domain=""),
        ValidationError,
        None,
        "application_domain",
        id="empty_domain",
    ),
    pytest.param(
        lambda: bc(application_domain="bottom"),
        ValidationError,
        None,
        "application_domain",
        id="invalid_domain",
    ),
    pytest.param(
        lambda: bc(id="west_side", application_domain="top"),
        ValidationError,
        None,
        "application_domain",
        id="dirichlet_domain_mismatch",
    ),
    pytest.param(
        lambda: bc(id="drainage", application_domain="west side", value=1.0),
        ValidationError,
        None,
        "application_domain",
        id="drain_domain_mismatch",
    ),
    pytest.param(
        lambda: bc(value=1.0, forcing={"kind": "constant", "value": 2.0}),
        ValidationError,
        None,
        "forcing",
        id="value_and_forcing",
    ),
    pytest.param(
        lambda: bc(value=None, forcing={"kind": "constant", "value": 2.0}, data_value=True),
        ValidationError,
        None,
        "data_value",
        id="forcing_with_data_value",
    ),
    pytest.param(
        lambda: bc(id="drainage", value=None, forcing={"kind": "constant", "value": 2.0}),
        ValidationError,
        None,
        "forcing",
        id="forcing_on_a_drain",
    ),
    pytest.param(
        lambda: bc(
            value=None, units="cm", forcing={"kind": "constant", "value": 2.0, "units": "mm"}
        ),
        ValidationError,
        None,
        "units",
        id="units_conflict_with_forcing_units",
    ),
    pytest.param(
        lambda: bc(
            value=None, units="m", forcing={"kind": "constant", "value": 2.0, "units": "m3/s"}
        ),
        ValidationError,
        None,
        "units",
        id="forcing_unit_not_a_length",
    ),
    # wells
    pytest.param(
        lambda: well(flux=None, forcing=None), ValidationError, None, "flux", id="well_without_rate"
    ),
    pytest.param(
        lambda: well(flux=-1.0, forcing={"kind": "constant", "value": -2.0}),
        ValidationError,
        None,
        "flux",
        id="well_flux_and_forcing",
    ),
    pytest.param(
        lambda: well(flux=float("nan")), ValidationError, None, "flux", id="well_flux_nan"
    ),
    pytest.param(lambda: well(flux=[]), ValidationError, None, "flux", id="well_flux_empty"),
    pytest.param(lambda: well(flux=[1.0, True]), TypeError, None, "flux", id="well_flux_item_bool"),
    pytest.param(
        lambda: well(units="m"), ValidationError, None, "units", id="well_unit_not_a_discharge"
    ),
    pytest.param(
        lambda: well(
            flux=None, units="m3/day", forcing={"kind": "constant", "value": 1.0, "units": "l/s"}
        ),
        ValidationError,
        None,
        "units",
        id="well_units_conflict_with_forcing",
    ),
    pytest.param(
        lambda: well(location={"kind": "cell", "cell": [0, 0]}),
        ValidationError,
        None,
        "cell",
        id="well_cell_two_values",
    ),
    pytest.param(
        lambda: well(location={"kind": "cell", "cell": [0, -1, 0]}),
        ValidationError,
        None,
        "cell",
        id="well_cell_negative",
    ),
    pytest.param(
        lambda: well(location={"kind": "cell", "cell": [0.5, 0, 0]}),
        TypeError,
        None,
        "cell",
        id="well_cell_not_an_integer",
    ),
    pytest.param(
        lambda: well(location={"kind": "cell", "cell": {"lay": 0, "row": 0}}),
        ValidationError,
        None,
        "cell",
        id="well_cell_mapping_incomplete",
    ),
    pytest.param(
        lambda: well(location={"kind": "relative_xy", "x_rel": 1.5, "y_rel": 0.5}),
        ValidationError,
        None,
        "x_rel",
        id="well_relative_out_of_range",
    ),
    pytest.param(
        lambda: well(location={"kind": "absolute_xy", "x": float("nan"), "y": 0.0}),
        ValidationError,
        None,
        "coordinates",
        id="well_xy_nan",
    ),
    pytest.param(
        lambda: well(location={"kind": "absolute_xy", "x": 1.0, "y": 0.0, "cell": [0, 0, 0]}),
        ValidationError,
        None,
        "location",
        id="well_location_mixed_fields",
    ),
]


@pytest.mark.parametrize(("build", "error", "code", "word"), OPTIONS)
def test_an_options_refusal(build, error, code, word):
    with pytest.raises(error) as raised:
        build()
    assert word in str(raised.value)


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


def _one_period_axis() -> object:
    return axis_of(
        TimeOptions.model_validate(
            {
                "start_datetime": "2003-01-01",
                "end_datetime": "2003-01-30",
                "step_value": 30,
                "step_unit": "day",
            }
        ),
        steady=False,
    )


def _unstructured():
    from dataclasses import replace

    return replace(with_sides(quads()), shape=None)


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
        "coordinates",
        id="well_outside_the_mesh",
    ),
    pytest.param(
        lambda: well_cell(
            with_sides(quads()), column(), "W1", well(location={"kind": "cell", "cell": [7, 0, 0]})
        ),
        ConfigError,
        "E101",
        "layer",
        id="well_layer_outside",
    ),
    pytest.param(
        lambda: well_cell(
            with_sides(quads()), column(), "W1", well(location={"kind": "cell", "cell": [0, 1, 1]})
        ),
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
        lambda: well_rates("W1", well(flux=[-1.0, -2.0]), _axis(), Path(".")),
        ConfigError,
        "E101",
        "flux",
        id="well_flux_length",
    ),
    pytest.param(
        lambda: well_rates("W1", well(flux=[-1.0, -2.0, -3.0]), _one_period_axis(), Path(".")),
        ConfigError,
        "E101",
        "flux",
        id="well_flux_list_with_one_period",
    ),
    pytest.param(
        lambda: build_boundaries(
            {
                "ocean": BoundaryOptions.model_validate(
                    {"enabled": True, "id": "ocean", "value": [1.0, 2.0]}
                )
            },
            with_sides(quads()),
            np.arange(6.0),
            k(),
            column=column(),
            time=_one_period_axis(),
        ),
        ValueError,
        None,
        "value",
        id="value_list_with_one_period",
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
        "support_label",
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
        "stream",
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
        "sink_fill",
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
        "sink",
        id="sink_mask_size",
    ),
]


@pytest.mark.parametrize(("build", "error", "code", "word"), DIRECT)
def test_a_direct_refusal(build, error, code, word):
    with pytest.raises(error) as raised:
        build()
    if code is not None:
        assert raised.value.code == code
    assert word in str(raised.value)


def test_heads_below_the_bottom_refusal():
    from hydromodpy.model.boundaries import FixedHead, check_heads_above_bottom

    heads = (FixedHead("west_side", "west", np.array([0]), np.array([0]), np.array([[1.0]])),)
    with pytest.raises(SolverError) as raised:
        check_heads_above_bottom(with_sides(quads()), column(), heads)
    assert raised.value.code == "E405"
    assert "bottom" in str(raised.value)
