"""Budget kernels: the sign rule, a closing budget, the percent discrepancy, the seepage band.

A per-cell flux is positive when water enters the aquifer and negative when it leaves it.
The property tests draw random flux stacks and check the laws: a budget closes when the
storage term takes up the net of the other terms (total inflow equals total outflow), the
helpers agree on the outflow of a step, only the release terms feed the release, and the percent
discrepancy is zero for a closed balance and follows the sign of the imbalance.
"""

from __future__ import annotations

import math

import numpy as np
import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from hydromodpy.budget import (
    inflow_outflow,
    outflow_per_cell,
    percent_error,
    release_per_cell,
    seepage_mask,
)

# A drawn flux stays above the no-flux marker, so every drawn value is a flux; two drawn
# values summed still do. The shapes are fixed so the nested lists read as one array.
FLUX = st.floats(min_value=-4.0e3, max_value=4.0e3, allow_nan=False, allow_infinity=False)
STACK = st.lists(
    st.lists(st.lists(FLUX, min_size=4, max_size=4), min_size=2, max_size=2),
    min_size=2,
    max_size=2,
)  # (time, layer, cell)


@given(recharge=STACK, drain=STACK)
def test_a_budget_closes_when_storage_takes_up_the_net_of_the_other_terms(recharge, drain):
    # Every term is positive into the cell, storage too (water released from storage),
    # so the sum of all the terms of a cell is zero.
    external = [np.asarray(recharge), np.asarray(drain)]
    storage = -(external[0] + external[1])
    sides = [inflow_outflow(term) for term in [*external, storage]]
    total_in = sum(inflow for inflow, _ in sides)
    total_out = sum(outflow for _, outflow in sides)
    assert (total_in >= 0.0).all() and (total_out >= 0.0).all()
    # The net cancels to zero, so the tolerance is relative to the gross of the budget.
    atol = 1e-12 * sum(float(np.abs(term).sum()) for term in [*external, storage])
    np.testing.assert_allclose(total_in, total_out, rtol=0.0, atol=atol)
    storage_in, storage_out = sides[-1]
    external_net = sum(term.sum(axis=(1, 2)) for term in external)
    np.testing.assert_allclose(external_net, storage_out - storage_in, rtol=0.0, atol=atol)


@given(stack=STACK)
def test_the_per_cell_outflow_sums_to_the_outflow_of_the_step(stack):
    signed = np.asarray(stack)
    _, outflow = inflow_outflow(signed)
    np.testing.assert_allclose(outflow_per_cell(signed).sum(axis=1), outflow, rtol=1e-12)


@given(stack=STACK, drain=STACK)
def test_only_the_release_terms_feed_the_release(stack, drain):
    budget = {"recharge": np.asarray(stack), "drain": np.asarray(drain)}
    expected = outflow_per_cell(np.asarray(drain))
    np.testing.assert_allclose(release_per_cell(budget), expected, rtol=1e-12)


@given(total=st.floats(0.0, 1e9, allow_nan=False))
def test_a_closed_balance_has_zero_percent_error(total):
    assert percent_error(total, total, 0.0) == 0.0
    assert percent_error(0.0, 0.0, 0.0) == 0.0  # no flow at all is closed too


@given(
    total_in=st.floats(1.0, 1e9, allow_nan=False),
    total_out=st.floats(1.0, 1e9, allow_nan=False),
)
def test_the_percent_discrepancy_follows_the_sign_of_the_imbalance(total_in, total_out):
    assume(total_in != total_out)
    error = percent_error(total_in, total_out, total_in - total_out)
    assert math.copysign(1.0, error) == math.copysign(1.0, total_in - total_out)


# Special cases, one row each with the reason in the row name.
SPECIAL = [
    pytest.param(
        [[-9999.0, np.nan]], None, [np.nan], [np.nan], id="no_flux_anywhere_reads_nan_on_both_sides"
    ),
    pytest.param(
        [[np.nan, 1.0]], [True, False], [np.nan], [np.nan], id="no_flux_on_the_support_reads_nan"
    ),
    pytest.param([[1.0, -2.0]], [0.5, 0.5], [0.5], [1.0], id="a_half_weight_halves_both_sides"),
    pytest.param([[[1.0], [-0.4]]], None, [1.0], [0.4], id="each_layer_is_split_on_its_own"),
    pytest.param([[1.0, -2.0]], None, [1.0], [2.0], id="a_2d_stack_reads_as_one_layer"),
]


@pytest.mark.parametrize(("stack", "support", "inflow", "outflow"), SPECIAL)
def test_the_special_cases_of_the_split(stack, support, inflow, outflow):
    got_in, got_out = inflow_outflow(np.asarray(stack, dtype=float), support)
    np.testing.assert_allclose(got_in, inflow)
    np.testing.assert_allclose(got_out, outflow)


@pytest.mark.parametrize(
    ("stack", "support", "match"),
    [
        (np.zeros(3), None, "budget stack"),
        (np.zeros((1, 1, 1, 3)), None, "budget stack"),
        (np.zeros((1, 3)), np.ones(2, dtype=bool), "support holds 2 cells"),
    ],
    ids=["one_dim", "four_dim", "support_size"],
)
def test_a_bad_stack_or_support_is_refused(stack, support, match):
    with pytest.raises(ValueError, match=match):
        inflow_outflow(stack, support)


def test_the_release_is_none_without_a_release_term():
    assert release_per_cell({"recharge": np.ones((1, 2))}) is None


# A cell seeps when the water table sits at or above ground minus half the band.
# Band 2 m under a ground at 10 m: the threshold is 9 m, and the threshold itself seeps.
@pytest.mark.parametrize(
    ("watertable", "band", "expected"),
    [
        ([8.9, 9.0, 9.5, 10.0], 2.0, [False, True, True, True]),
        ([9.9, 10.0, 10.1], 0.0, [False, True, True]),
    ],
)
def test_the_seepage_band_threshold_is_inclusive(watertable, band, expected):
    ground = np.full(len(watertable), 10.0)
    mask = seepage_mask(np.array(watertable), ground, band)
    assert mask.dtype == bool
    assert mask.tolist() == expected
