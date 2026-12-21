"""Store kernels: the 16-bit mantissa rounding of the compact precision, sentinels, conform, refusals."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from hydromodpy.errors import ResultsError, UnknownFieldError
from hydromodpy.store import (
    TABLES,
    check_field,
    check_table,
    conform,
    mask_sentinels,
    round_mantissa,
    stored,
    table_columns,
)

FLOAT32_MAX = float(np.finfo(np.float32).max)
ULP16 = 2.0**-16  # spacing of a float in [1, 2) with 16 explicit mantissa bits

# (input, rounded). One bit of 2**-17 is half a step: ties go to the even mantissa.
# 130.123456789 rounds to 130 + 63/512 = 130.123046875 at 16 kept bits.
ROUNDING = [
    (1.0, 1.0),
    (1.0 + 2.0**-17, 1.0),  # tie, lower mantissa is even
    (1.0 + ULP16, 1.0 + ULP16),
    (1.0 + 3 * 2.0**-17, 1.0 + 2 * ULP16),  # tie, upper mantissa is even
    (1.0 + 2.0**-16 + 2.0**-17, 1.0 + 2 * ULP16),
    (1.0 + 2.0**-17 + 2.0**-30, 1.0 + ULP16),  # just above a tie goes up
    (-1.0 - 3 * 2.0**-17, -1.0 - 2 * ULP16),
    (130.123456789, 130.123046875),
    (0.0, 0.0),
]


@pytest.mark.parametrize(("value", "expected"), ROUNDING)
def test_round_mantissa_rows(value, expected):
    out = round_mantissa([value])
    assert out.dtype == np.float32
    assert float(out[0]) == expected


def test_relative_error_stays_under_half_a_step():
    # Half a kept step is 2**-17 relative, on values spread over 60 decades.
    rng = np.random.default_rng(20260929)
    spread = 10.0 ** rng.uniform(-30.0, 30.0, 50_000) * rng.choice([-1.0, 1.0], 50_000)
    relative = np.abs(round_mantissa(spread).astype(np.float64) - spread) / np.abs(spread)
    assert relative.max() <= 2.0**-17


def test_zeros_keep_their_sign():
    out = round_mantissa([0.0, -0.0])
    assert np.signbit(out).tolist() == [False, True]


def test_subnormals_stay_finite_with_their_sign():
    tiny = np.array([1e-40, -1e-40])
    out = round_mantissa(tiny)
    assert np.isfinite(out).all()
    assert np.sign(out).tolist() == [1.0, -1.0]
    assert np.abs(out.astype(np.float64) - tiny).max() <= 2.0**-149


def test_float32_edge_does_not_overflow():
    edge = np.array([FLOAT32_MAX, -FLOAT32_MAX])
    out = round_mantissa(edge)
    assert np.isfinite(out).all()
    assert np.sign(out).tolist() == [1.0, -1.0]


def test_nan_and_inf_pass_through():
    out = round_mantissa([np.nan, np.inf, -np.inf])
    assert np.isnan(out[0])
    assert out[1] == np.inf
    assert out[2] == -np.inf


@pytest.mark.parametrize(
    ("values", "kept", "match"),
    [
        ([1.0, 1e39], 16, "float32 range"),
        ([1.0], 0, "kept_bits"),
        ([1.0], 24, "kept_bits"),
    ],
    ids=["beyond_float32", "zero_bits", "twenty_four_bits"],
)
def test_round_mantissa_refusals(values, kept, match):
    with pytest.raises(ValueError, match=match):
        round_mantissa(values, kept)


def test_round_mantissa_does_not_write_into_its_input():
    source = np.array([1.0 + 3 * 2.0**-17])
    round_mantissa(source)
    assert source[0] == 1.0 + 3 * 2.0**-17


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([1.0, 1e20, 1.0000001e20, -2e30], [1.0, 1e20, np.nan, np.nan]),  # 1e20 itself is kept
        ([-9999.0, 5.0], [-9999.0, 5.0]),  # -9999 is a flux marker of budget, not a sentinel here
        ([np.nan, 3.0], [np.nan, 3.0]),
    ],
)
def test_mask_sentinels_rows(values, expected):
    np.testing.assert_array_equal(mask_sentinels(np.array(values)), expected)


def test_mask_sentinels_leaves_integers_as_given():
    ints = np.array([1, 10**18], dtype=np.int64)
    assert mask_sentinels(ints) is ints


def test_stored_masks_then_rounds():
    out = stored(np.array([1.0 + 3 * 2.0**-17, 1e30]))
    assert out.dtype == np.float32
    assert float(out[0]) == 1.0 + 2 * ULP16
    assert np.isnan(out[1])


def test_stored_exact_keeps_float64_and_masks():
    out = stored(np.array([130.123456789, 1e30]), "exact")
    assert out.dtype == np.float64
    assert out[0] == 130.123456789
    assert np.isnan(out[1])


def test_check_field_accepts_a_known_name():
    check_field("head")


@pytest.mark.parametrize("name", ["heads", "", "budget/drain"])
def test_check_field_refuses_an_unknown_name(name):
    with pytest.raises(UnknownFieldError, match="HMPY.E901"):
        check_field(name)


def test_check_table_refusals():
    with pytest.raises(ResultsError, match="HMPY.E901: the table 'nope'"):
        check_table("nope", pd.DataFrame())
    with pytest.raises(ResultsError, match=r"HMPY.E901: table budgets has no columns \['flux'\]"):
        check_table("budgets", pd.DataFrame({"flux": [1.0]}))


def test_table_columns_follow_the_stored_order():
    assert table_columns("budgets") == [
        "sim_id",
        "timestep",
        "zone_id",
        "component",
        "flux_in",
        "flux_out",
        "unit",
    ]


def test_conform_orders_columns_fills_absent_ones_and_sets_sim_id():
    frame = pd.DataFrame({"unit": ["m3 s-1"], "timestep": [3], "component": ["drain"]})
    out = conform("budgets", frame, sim_id="s1")
    assert list(out.columns) == table_columns("budgets")
    assert out.loc[0, "sim_id"] == "s1"
    assert out.loc[0, "timestep"] == 3
    assert out["flux_in"].isna().all()
    assert list(frame.columns) == ["unit", "timestep", "component"]  # the input is not touched


def test_conform_without_sim_id_leaves_it_null():
    out = conform("budgets", pd.DataFrame({"timestep": [1]}))
    assert out["sim_id"].isna().all()


def test_conform_floors_timestamps_to_the_millisecond_in_utc():
    frame = pd.DataFrame(
        {"param_name": ["K"], "valid_from": [pd.Timestamp("2003-01-01 12:00:00.123456")]}
    )
    out = conform("parameters", frame)
    stamp = out.loc[0, "valid_from"]
    assert stamp == pd.Timestamp("2003-01-01 12:00:00.123", tz="UTC")


def test_every_table_has_its_key_inside_its_columns():
    for name, table in TABLES.items():
        assert set(table.pk) <= set(table_columns(name)), name
