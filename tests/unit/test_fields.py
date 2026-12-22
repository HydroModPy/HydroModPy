"""FIELDS: every row has a known shape and reduction, budget terms carry sign_convention, CF/UGRID attrs."""

from __future__ import annotations

import pytest

from hydromodpy.fields import (
    AQUIFER_SUBSET_TERMS,
    DIMENSIONS,
    FIELDS,
    SERIES,
    cf_attributes,
    solute_slug,
)

BUDGET = sorted(n for n in FIELDS if n.startswith("budget_"))


@pytest.mark.parametrize("name", sorted(FIELDS))
def test_each_row_is_complete(name):
    f = FIELDS[name]
    assert f.shape in DIMENSIONS
    assert f.units != "" and f.long_name and f.quantity and f.label
    assert f.reduction in ("sum", "mean", "none")


def test_a_series_does_not_reuse_a_field_name():
    assert not set(SERIES) & set(FIELDS)


def test_the_budget_terms_are_the_registered_ones():
    assert set(BUDGET) == {
        "budget_recharge",
        "budget_drain",
        "budget_drain_to_mover",
        "budget_storage",
        "budget_storage_elastic",
        "budget_storage_yield",
        "budget_evapotranspiration",
        "budget_general_head",
        "budget_river",
        "budget_well",
        "budget_stream",
        "budget_lake",
        "budget_constant_head",
        "budget_dry_deficit",
        "budget_surface_excess",
    }


def test_non_summed_terms_do_not_start_with_budget():
    for name in AQUIFER_SUBSET_TERMS | {"transfer_mover", "transfer_stream", "transfer_lake"}:
        assert name in FIELDS
        assert not name.startswith("budget_")


@pytest.mark.parametrize("name", BUDGET)
def test_a_budget_term_is_a_time_varying_flow_in_m3_s(name):
    f = FIELDS[name]
    assert f.units == "m3 s-1"
    assert f.reduction == "sum"
    assert f.shape == ("time_face" if name == "budget_surface_excess" else "time_layer_face")


@pytest.mark.parametrize("name", BUDGET)
def test_a_budget_term_carries_the_sign_rule(name):
    rule = cf_attributes(name)["sign_convention"]
    assert "positive" in rule and "enters" in rule and "negative" in rule and "leaves" in rule


def test_only_aquifer_budget_and_subset_fields_carry_a_sign_convention():
    carrying = {n for n in FIELDS if "sign_convention" in cf_attributes(n)}
    assert carrying == set(BUDGET) | AQUIFER_SUBSET_TERMS


def test_cf_attributes_of_head():
    attrs = cf_attributes("head")
    assert attrs["units"] == "m"
    assert "coordinates" not in attrs
    assert "valid_min" not in attrs
    assert attrs["mesh"] == "mesh"
    assert attrs["location"] == "face"
    assert attrs["cell_methods"] == "time: point area: mean"
    assert attrs["cell_measures"] == "area: cell_area"
    assert attrs["grid_mapping"] == "crs"
    assert attrs["csdms_standard_name"] == "subsurface_water__hydraulic_head"
    assert "sign_convention" not in attrs


def test_cf_attributes_have_no_booleans_or_valid_min():
    for name in FIELDS:
        attrs = cf_attributes(name)
        assert "coordinates" not in attrs
        assert "valid_min" not in attrs
        assert not any(isinstance(v, bool) for v in attrs.values())


def test_cf_attributes_of_a_connection_field_have_no_mesh_location():
    attrs = cf_attributes("connection_flow")
    assert attrs["cell_methods"] == "time: mean"
    assert "location" not in attrs and "mesh" not in attrs and "grid_mapping" not in attrs


def test_solute_slug_normalizes_names():
    assert solute_slug("NO3") == "no3"
    assert solute_slug("Cl-") == "cl"
    assert solute_slug("nitrate_1") == "nitrate_1"
