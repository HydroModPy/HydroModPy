"""Layer bottoms and idomain: values computed once with the v2 `layer_stack`."""

from __future__ import annotations

import numpy as np
import pytest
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
ALL_ACTIVE = [[1, 1, 1, 1, 0, 1]]

CASES = {
    "constant": (
        {"genmtd_lay": "constant", "nlay": 3},
        [
            [
                66.66666666666667,
                80.0,
                36.66666666666667,
                79.83333333333333,
                -9999.0,
                59.96666666666667,
            ],
            [
                33.33333333333334,
                60.0,
                23.333333333333336,
                79.66666666666667,
                -9999.0,
                59.93333333333333,
            ],
            [0.0, 40.0, 10.0, 79.5, -9999.0, 59.9],
        ],
        ALL_ACTIVE * 3,
    ),
    "decay": (
        {"genmtd_lay": "decay", "nlay": 4, "lay_decay": 1.2},
        [
            [
                81.37108792846499,
                88.82265275707898,
                42.54843517138599,
                79.90685543964233,
                -9999.0,
                59.981371087928466,
            ],
            [
                59.01639344262295,
                75.40983606557377,
                33.60655737704918,
                79.79508196721312,
                -9999.0,
                59.959016393442624,
            ],
            [
                32.19076005961253,
                59.31445603576752,
                22.876304023845012,
                79.66095380029806,
                -9999.0,
                59.93219076005961,
            ],
            [0.0, 40.0, 10.0, 79.5, -9999.0, 59.9],
        ],
        ALL_ACTIVE * 4,
    ),
    "list": (
        {"genmtd_lay": "list", "lay_proportions": [0.1, 0.2, 0.3, 0.4]},
        [
            [90.0, 94.0, 46.0, 79.95, -9999.0, 59.99],
            [70.0, 82.0, 38.0, 79.85, -9999.0, 59.97],
            [39.99999999999999, 63.99999999999999, 25.999999999999996, 79.7, -9999.0, 59.94],
            [0.0, 40.0, 10.0, 79.5, -9999.0, 59.9],
        ],
        ALL_ACTIVE * 4,
    ),
    "surfaces pass_through": (
        {"genmtd_lay": "surfaces", "pinch_out": "pass_through", "layer": TABLES},
        [
            [70.0, 70.0, 20.0, 79.5, -9999.0, 59.9],
            [60.0, 70.0, 20.0, 79.5, -9999.0, 59.9],
            [35.0, 40.0, 20.0, 79.5, -9999.0, 59.9],
            [0.0, 40.0, 10.0, 79.5, -9999.0, 59.9],
        ],
        [[1, 1, 1, 1, 0, 1], [1, -1, -1, -1, 0, -1], [1, 1, -1, -1, 0, -1], [1, -1, 1, -1, 0, -1]],
    ),
    "surfaces keep_min_thickness": (
        {"genmtd_lay": "surfaces", "pinch_out": "keep_min_thickness", "layer": TABLES},
        [
            [70.0, 70.0, 20.0, 75.0, -9999.0, 55.0],
            [60.0, 65.0, 15.0, 70.0, -9999.0, 50.0],
            [35.0, 40.0, 14.9, 69.9, -9999.0, 49.9],
            [0.0, 39.9, 10.0, 69.80000000000001, -9999.0, 49.8],
        ],
        ALL_ACTIVE * 4,
    ),
}


@pytest.mark.parametrize("name", CASES)
def test_stack_equals_the_v2(name):
    table, botm, idomain = CASES[name]
    stack = layer_stack(TOP, BOTTOM, INVALID, Layers.model_validate(table), BASES)
    np.testing.assert_array_equal(stack.botm, np.array(botm))
    np.testing.assert_array_equal(stack.idomain, np.array(idomain))


REFUSED = [
    ({"genmtd_lay": "list", "lay_proportions": []}, "lay_proportions cannot be empty"),
    (
        {"genmtd_lay": "list", "lay_proportions": [0.5, -0.5, 1.0]},
        "lay_proportions values must be strictly",
    ),
    ({"genmtd_lay": "list", "lay_proportions": [0.5, 0.4]}, "lay_proportions must sum to 1.0"),
    ({"genmtd_lay": "list"}, "lay_proportions is required"),
    ({"genmtd_lay": "decay", "nlay": 3}, "lay_decay is required"),
    ({"genmtd_lay": "decay", "nlay": 3, "lay_decay": 1.0}, "lay_decay must be > 1.0"),
    ({"nlay": None}, "nlay is required"),
    ({"layer": [{"name": "a"}]}, "[[domain.layers.layer]] is read only with genmtd_lay"),
    ({"genmtd_lay": "surfaces"}, "needs at least one [[domain.layers.layer]]"),
    ({"genmtd_lay": "surfaces", "layer": [{"name": "a"}, {"name": "a"}]}, "names a layer twice"),
    (
        {"genmtd_lay": "surfaces", "layer": [{"name": "a"}, {"name": "b"}]},
        "layer 'a' gives no base",
    ),
    (
        {"genmtd_lay": "surfaces", "layer": [{"name": "a", "depth": 5.0, "elevation": 1.0}]},
        "layer 'a' gives its base with depth and elevation",
    ),
    (
        {"genmtd_lay": "surfaces", "layer": [{"name": "a", "depth": 5.0}]},
        "the last layer 'a' gives its base with depth",
    ),
]


@pytest.mark.parametrize(("table", "start"), REFUSED)
def test_a_table_is_refused(table, start):
    with pytest.raises(ValidationError) as error:
        Layers.model_validate(table)
    assert start in str(error.value)


def test_nlay_beside_a_list_is_ignored():
    layers = Layers.model_validate({"genmtd_lay": "list", "nlay": 7, "lay_proportions": [0.5, 0.5]})
    assert layers.layer_count == 2


def test_traits():
    one, many = Layers(), Layers(nlay=2)
    surfaces = Layers.model_validate({"genmtd_lay": "surfaces", "layer": [{"name": "a"}]})
    asks, passes = TRAITS["layers"][1], TRAITS["pass_through"][1]
    assert [asks(one), asks(many), asks(surfaces)] == [False, True, True]
    assert [passes(one), passes(many), passes(surfaces)] == [False, False, True]


def test_a_layer_base_must_be_declared_and_read():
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
    assert rule(Domain, Data()).startswith("[domain.layers] reads the base surfaces ['s']")
    assert rule(Domain, Data("s", "t")).startswith("[data.layer_base] declares ['t']")


def test_a_bottom_above_the_top_is_refused():
    assert_bottom_below_top(TOP, BOTTOM, -9999.0)
    with pytest.raises(ConfigError, match=r"1/5 violations, max\(bottom - top\)=10"):
        assert_bottom_below_top(TOP, np.where(TOP == 80.0, 90.0, BOTTOM), -9999.0)
    with pytest.raises(ConfigError, match="no finite overlapping valid cell"):
        assert_bottom_below_top(np.full(2, -9999.0), np.full(2, -9999.0), -9999.0)


def test_an_active_cell_needs_a_thickness():
    check_interfaces(np.array([10.0]), np.array([[5.0], [5.0]]), np.array([[1], [-1]]))
    with pytest.raises(SolverError, match=r"1 cell\(s\) of the layer stack have a top below"):
        check_interfaces(np.array([10.0]), np.array([[5.0], [5.0]]), np.array([[1], [1]]))
