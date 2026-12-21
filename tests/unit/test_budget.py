"""Budget kernels: the sign split of a flux stack, the percent error, the seepage band."""

from __future__ import annotations

import numpy as np
import pytest

from hydromodpy.budget import (
    inflow_outflow,
    outflow_per_cell,
    percent_error,
    release_per_cell,
    seepage_mask,
)

_T, _F = True, False

# (stack, support, inflow, outflow). Rows of the v2 test_flux.py. A positive element enters
# the aquifer, a negative one leaves it, -9999 is a no-flux marker, NaN is no data.
SPLITS = [
    pytest.param([[-3.0, 4.0]], None, [4.0], [3.0], id="sign"),
    pytest.param([[5.0, 100.0, 7.0, 200.0]], [_T, _F, _T, _F], [12.0], [0.0], id="mask_in"),
    pytest.param([[-3.0, -1000.0, 4.0, 9999.0]], [_T, _F, _T, _F], [4.0], [3.0], id="mask_out"),
    pytest.param([[10.0, -9999.0, 30.0]], None, [40.0], [0.0], id="sentinel_whole"),
    pytest.param([[10.0, -9999.0, 30.0]], [_T, _T, _T], [40.0], [0.0], id="sentinel_mask"),
    pytest.param([[1.0, np.nan, -2.0]], None, [1.0], [2.0], id="nan_skipped"),
    pytest.param([[-9999.0, np.nan]], None, [np.nan], [np.nan], id="no_flux_is_nan"),
    pytest.param([[np.nan, 1.0]], [_T, _F], [np.nan], [np.nan], id="none_on_support"),
    pytest.param([[[1.0, 2.0, 3.0], [10.0, 20.0, 30.0]]], None, [66.0], [0.0], id="two_layers"),
    pytest.param([[[1.0], [-0.4]]], None, [1.0], [0.4], id="mixed_layers_split"),
    pytest.param([[[1.0], [-0.4]]], [0.5], [0.5], [0.2], id="mixed_layers_weighted"),
    pytest.param([[1.0, -2.0, 4.0, np.nan]], [1.0, 0.5, 0.25, 1.0], [2.0], [1.0], id="weights"),
    pytest.param([[np.nan, 4.0]], [1.0, 0.0], [np.nan], [np.nan], id="weight_none_counted"),
    pytest.param([[-1.0, -2.0], [3.0, -9999.0]], None, [0.0, 3.0], [3.0, 0.0], id="steps"),
]


@pytest.mark.parametrize(("stack", "support", "inflow", "outflow"), SPLITS)
def test_inflow_outflow_split(stack, support, inflow, outflow):
    support = None if support is None else np.asarray(support)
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
def test_inflow_outflow_refusals(stack, support, match):
    with pytest.raises(ValueError, match=match):
        inflow_outflow(stack, support)


def test_net_is_kept_when_layers_split():
    stack = np.array([[[1.0, -3.0], [-0.4, 2.0]]])
    inflow, outflow = inflow_outflow(stack)
    assert (inflow[0], outflow[0]) == pytest.approx((3.0, 3.4))
    assert inflow[0] - outflow[0] == pytest.approx(stack.sum())


def test_outflow_per_cell_sums_the_layers_and_skips_markers():
    stack = np.array([[[-1.0, 2.0, -9999.0], [-0.5, -3.0, -4.0]]])  # (time, layer, cell)
    np.testing.assert_allclose(outflow_per_cell(stack), [[1.5, 3.0, 4.0]])


def test_release_per_cell_adds_the_release_terms_only():
    budget = {
        "drain": np.array([[-1.0, 0.0]]),
        "stream": np.array([[-0.25, -2.0]]),
        "recharge": np.array([[5.0, 5.0]]),  # not a release term
    }
    np.testing.assert_allclose(release_per_cell(budget), [[1.25, 2.0]])


def test_release_per_cell_is_none_without_a_release_term():
    assert release_per_cell({"recharge": np.ones((1, 2))}) is None


# percent error is 100 (in - out) / mean(in, out). Hand rows.
@pytest.mark.parametrize(
    ("total_in", "total_out", "diff", "expected"),
    [
        (10.0, 8.0, 2.0, 100.0 * 2.0 / 9.0),
        (8.0, 10.0, -2.0, -100.0 * 2.0 / 9.0),
        (5.0, 5.0, 0.0, 0.0),
        (0.0, 0.0, 0.0, 0.0),  # both sides empty, no division by zero
        (1.0, 0.0, 1.0, 200.0),  # mean is 0.5
    ],
)
def test_percent_error_rows(total_in, total_out, diff, expected):
    assert percent_error(total_in, total_out, diff) == pytest.approx(expected)


# A cell seeps when the water table sits at or above ground minus half the band.
# Band 2 m under a ground at 10 m: the threshold is 9 m.
@pytest.mark.parametrize(
    ("watertable", "band", "expected"),
    [
        ([8.9, 9.0, 9.5, 10.0], 2.0, [False, True, True, True]),
        ([9.9, 10.0, 10.1], 0.0, [False, True, True]),  # no band, the surface itself
    ],
)
def test_seepage_mask_rows(watertable, band, expected):
    ground = np.full(len(watertable), 10.0)
    mask = seepage_mask(np.array(watertable), ground, band)
    assert mask.dtype == bool
    assert mask.tolist() == expected
