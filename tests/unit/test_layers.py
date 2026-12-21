"""Layer discretization invariants, closed forms, refusals, and Hypothesis properties."""

from __future__ import annotations

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.model.layers import (
    RULES,
    TRAITS,
    Layers,
    assert_bottom_below_top,
    check_interfaces,
    layer_stack,
)

TOP = np.array([100.0, 100.0, 50.0, 80.0, -9999.0, 60.0])
BOTTOM = np.array([0.0, 40.0, 10.0, 79.5, -9999.0, 59.9])
INVALID = np.array([0, 0, 0, 0, 1, 0], dtype=bool)
BASES = {"s": np.array([60.0, 95.0, 45.0, 79.0, -9999.0, 59.95])}
TABLES = [
    {"name": "a", "thickness": 30.0, "min_thickness": 5.0},
    {"name": "b", "surface": "s", "min_thickness": 5.0},
    {"name": "c", "elevation": 35.0},
    {"name": "d"},
]


def _thickness(top: np.ndarray, botm: np.ndarray) -> np.ndarray:
    return np.vstack([top[None, :], botm[:-1]]) - botm


def test_constant_layers_divide_column_equally():
    stack = layer_stack(TOP, BOTTOM, INVALID, Layers(genmtd_lay="constant", nlay=4))
    valid = ~INVALID
    thick = _thickness(TOP[valid], stack.botm[:, valid])
    expected = (TOP[valid] - BOTTOM[valid]) / 4.0
    np.testing.assert_allclose(thick, np.broadcast_to(expected, thick.shape))
    np.testing.assert_allclose(stack.botm[-1, valid], BOTTOM[valid])
    assert np.all(stack.idomain[:, valid] == 1)
    assert np.all(stack.idomain[:, INVALID] == 0)
    assert np.all(stack.botm[:, INVALID] == -9999.0)


def test_decay_layers_thicken_geometrically():
    r = 1.5
    stack = layer_stack(TOP, BOTTOM, INVALID, Layers(genmtd_lay="decay", nlay=4, lay_decay=r))
    valid = ~INVALID
    thick = _thickness(TOP[valid], stack.botm[:, valid])
    np.testing.assert_allclose(thick[1:] / thick[:-1], r, rtol=1e-12)
    np.testing.assert_allclose(thick.sum(axis=0), TOP[valid] - BOTTOM[valid])


def test_list_layers_match_declared_proportions():
    shares = [0.1, 0.2, 0.3, 0.4]
    stack = layer_stack(TOP, BOTTOM, INVALID, Layers(genmtd_lay="list", lay_proportions=shares))
    valid = ~INVALID
    thick = _thickness(TOP[valid], stack.botm[:, valid])
    np.testing.assert_allclose(
        thick / (TOP[valid] - BOTTOM[valid])[None, :],
        np.broadcast_to(np.asarray(shares)[:, None], thick.shape),
        rtol=1e-12,
    )


def test_surfaces_pass_through_conserves_column_and_keeps_at_least_one_active():
    layers = Layers.model_validate(
        {"genmtd_lay": "surfaces", "pinch_out": "pass_through", "layer": TABLES}
    )
    stack = layer_stack(TOP, BOTTOM, INVALID, layers, BASES)
    valid = ~INVALID
    thick = _thickness(TOP[valid], stack.botm[:, valid])
    # Every valid column keeps at least one active layer and conserves total thickness.
    assert np.all((stack.idomain[:, valid] == 1).any(axis=0))
    assert np.all(thick[stack.idomain[:, valid] == 1] > 0.0)
    assert np.all(thick[stack.idomain[:, valid] == -1] == 0.0)
    np.testing.assert_allclose(thick.sum(axis=0), TOP[valid] - BOTTOM[valid])
    check_interfaces(TOP, stack.botm, stack.idomain)


def test_surfaces_keep_min_thickness_enforces_lower_bound():
    layers = Layers.model_validate(
        {"genmtd_lay": "surfaces", "pinch_out": "keep_min_thickness", "layer": TABLES}
    )
    stack = layer_stack(TOP, BOTTOM, INVALID, layers, BASES)
    valid = ~INVALID
    thick = _thickness(TOP[valid], stack.botm[:, valid])
    mins = np.array([lay.min_thickness for lay in layers.layer])[:, None]
    assert np.all(stack.idomain[:, valid] == 1)
    assert np.all(thick >= mins - 1e-12)
    check_interfaces(TOP, stack.botm, stack.idomain)


@given(
    n_cells=st.integers(min_value=1, max_value=12),
    nlay=st.integers(min_value=1, max_value=8),
    mode=st.sampled_from(["constant", "decay", "list"]),
    lay_decay=st.floats(min_value=1.05, max_value=3.0),
    top_vals=st.lists(st.floats(min_value=10.0, max_value=500.0), min_size=12, max_size=12),
    depths=st.lists(st.floats(min_value=0.5, max_value=200.0), min_size=12, max_size=12),
)
@settings(max_examples=50)
def test_property_layer_thicknesses_positive_and_sum_to_column(
    n_cells, nlay, mode, lay_decay, top_vals, depths
):
    top = np.asarray(top_vals[:n_cells], dtype=float)
    bottom = top - np.asarray(depths[:n_cells], dtype=float)
    invalid = np.zeros(n_cells, dtype=bool)
    if mode == "constant":
        spec = Layers(genmtd_lay="constant", nlay=nlay)
    elif mode == "decay":
        spec = Layers(genmtd_lay="decay", nlay=nlay, lay_decay=lay_decay)
    else:
        weights = np.arange(1, nlay + 1, dtype=float)
        spec = Layers(genmtd_lay="list", lay_proportions=(weights / weights.sum()).tolist())
    stack = layer_stack(top, bottom, invalid, spec)
    thick = _thickness(top, stack.botm)
    assert np.all(thick > 0.0)
    np.testing.assert_allclose(thick.sum(axis=0), top - stack.botm[-1], rtol=1e-11, atol=1e-11)
    np.testing.assert_allclose(stack.botm[-1], bottom, rtol=1e-11, atol=1e-11)


REFUSED = [
    {"genmtd_lay": "list", "lay_proportions": []},
    {"genmtd_lay": "list", "lay_proportions": [0.5, -0.5, 1.0]},
    {"genmtd_lay": "list", "lay_proportions": [0.5, 0.4]},
    {"genmtd_lay": "list"},
    {"genmtd_lay": "decay", "nlay": 3},
    {"genmtd_lay": "decay", "nlay": 3, "lay_decay": 1.0},
    {"nlay": None},
    {"layer": [{"name": "a"}]},
    {"genmtd_lay": "surfaces"},
    {"genmtd_lay": "surfaces", "layer": [{"name": "a"}, {"name": "a"}]},
    {"genmtd_lay": "surfaces", "layer": [{"name": "a"}, {"name": "b"}]},
    {"genmtd_lay": "surfaces", "layer": [{"name": "a", "depth": 5.0, "elevation": 1.0}]},
    {"genmtd_lay": "surfaces", "layer": [{"name": "a", "depth": 5.0}]},
]


@pytest.mark.parametrize("table", REFUSED)
def test_invalid_layer_options_are_refused(table):
    with pytest.raises(ValidationError):
        Layers.model_validate(table)


def test_nlay_ignored_for_list_and_surfaces():
    layers = Layers.model_validate({"genmtd_lay": "list", "nlay": 7, "lay_proportions": [0.5, 0.5]})
    assert layers.layer_count == 2


def test_traits():
    one, many = Layers(), Layers(nlay=2)
    surfaces = Layers.model_validate({"genmtd_lay": "surfaces", "layer": [{"name": "a"}]})
    asks, passes = TRAITS["layers"][1], TRAITS["pass_through"][1]
    assert [asks(one), asks(many), asks(surfaces)] == [False, True, True]
    assert [passes(one), passes(many), passes(surfaces)] == [False, False, True]


def test_layer_bases_rule():
    rule = RULES["refuse_layer_bases_that_do_not_match"][1]

    class Source:
        def __init__(self, name):
            self.name = name

    class Data:
        def __init__(self, *names):
            self.layer_base = (
                type("LayerBase", (), {"sources": [Source(n) for n in names]})() if names else None
            )

    class Domain:
        layers = Layers.model_validate(
            {"genmtd_lay": "surfaces", "layer": [{"name": "a", "surface": "s"}, {"name": "b"}]}
        )

    assert rule(Domain, Data("s")) is None
    assert rule(Domain, Data()) is not None
    assert rule(Domain, Data("s", "t")) is not None


def test_bottom_above_top_is_refused():
    assert_bottom_below_top(TOP, BOTTOM, -9999.0)
    with pytest.raises(ConfigError) as exc:
        assert_bottom_below_top(TOP, np.where(TOP == 80.0, 90.0, BOTTOM), -9999.0)
    assert exc.value.code == "E101"
    with pytest.raises(ConfigError) as exc:
        assert_bottom_below_top(np.full(2, -9999.0), np.full(2, -9999.0), -9999.0)
    assert exc.value.code == "E101"


def test_active_cell_requires_positive_thickness():
    check_interfaces(np.array([10.0]), np.array([[5.0], [5.0]]), np.array([[1], [-1]]))
    with pytest.raises(SolverError) as exc:
        check_interfaces(np.array([10.0]), np.array([[5.0], [5.0]]), np.array([[1], [1]]))
    assert exc.value.code == "E405"
