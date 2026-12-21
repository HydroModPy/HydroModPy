"""FIELDS: every row has a known shape, the budget terms carry the sign rule, CF attributes."""

from __future__ import annotations

import pytest

from hydromodpy.fields import (
    DIMENSIONS,
    FIELDS,
    NOT_AQUIFER_TERMS,
    SERIES,
    budget_field,
    cf_attributes,
    dimensions,
)

BUDGET = sorted(n for n, f in FIELDS.items() if f.path.startswith("budget/"))


@pytest.mark.parametrize("name", sorted(FIELDS))
def test_each_row_is_complete(name):
    f = FIELDS[name]
    assert f.shape in DIMENSIONS
    assert f.units != "" and f.long_name and f.quantity and f.label
    assert f.path and not f.path.startswith("/")
    assert dimensions(name) == DIMENSIONS[f.shape]


def test_paths_are_unique():
    paths = [f.path for f in FIELDS.values()]
    assert len(paths) == len(set(paths))


def test_a_series_does_not_reuse_a_field_name():
    assert not set(SERIES) & set(FIELDS)


def test_the_budget_terms_are_the_v2_list():
    assert set(BUDGET) == {
        "recharge",
        "drain",
        "drain_to_mover",
        "storage",
        "storage_ss",
        "storage_sy",
        "evapotranspiration",
        "general_head",
        "lake_to_mover",
        "stream_to_mover",
        "mover",
        "river",
        "well",
        "stream",
        "lake",
        "constant_head",
        "constant_head_stream",
        "surface_excess",
    }


@pytest.mark.parametrize("name", BUDGET)
def test_a_budget_term_is_a_time_varying_flow_in_m3_s(name):
    f = FIELDS[name]
    assert f.path == f"budget/{name}"
    assert f.units == "m3 s-1"
    # surface_excess is summed over the layers by the solver, so it has no layer axis.
    assert f.shape == ("time_face" if name == "surface_excess" else "time_layer_face")


@pytest.mark.parametrize("name", BUDGET)
def test_a_budget_term_carries_the_sign_rule_unless_it_is_between_packages(name):
    attrs = cf_attributes(name)
    if name in NOT_AQUIFER_TERMS:
        assert "sign_convention" not in attrs
    else:
        rule = attrs["sign_convention"]
        assert "positive" in rule and "enters" in rule and "negative" in rule and "leaves" in rule


def test_only_budget_fields_carry_a_sign_convention():
    carrying = {n for n in FIELDS if "sign_convention" in cf_attributes(n)}
    assert carrying == set(BUDGET) - NOT_AQUIFER_TERMS


def test_not_aquifer_terms_are_budget_terms():
    assert NOT_AQUIFER_TERMS <= set(BUDGET)


@pytest.mark.parametrize("term", BUDGET)
def test_budget_field_returns_the_term(term):
    assert budget_field(term) == term


@pytest.mark.parametrize("term", ["head", "nope", "outflow_drain"])
def test_budget_field_refuses_what_is_not_a_budget_term(term):
    with pytest.raises(KeyError):
        budget_field(term)


# Hand rows of the CF attributes of three fields.
def test_cf_attributes_of_head():
    attrs = cf_attributes("head")
    assert attrs["units"] == "m"
    assert attrs["coordinates"] == "time layer face"
    assert attrs["mesh"] == "mesh/topology"
    assert attrs["location"] == "face"
    assert attrs["cell_methods"] == "time: point area: mean"
    assert attrs["grid_mapping"] == "crs"
    assert attrs["csdms_standard_name"] == "subsurface_water__hydraulic_head"
    assert "sign_convention" not in attrs


def test_cf_attributes_of_concentration_hold_its_bounds():
    attrs = cf_attributes("concentration")
    assert attrs["valid_min"] == 0.0
    assert "valid_max" not in attrs


def test_cf_attributes_of_a_connection_field_have_no_mesh_location():
    attrs = cf_attributes("face_flow")
    assert attrs["coordinates"] == "time connection"
    assert attrs["cell_methods"] == "time: mean"
    assert "location" not in attrs and "mesh" not in attrs


def test_a_static_field_has_no_time_axis():
    assert dimensions("hydraulic_conductivity") == ("layer", "face")
