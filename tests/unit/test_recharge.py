"""Physical laws, sign split, evaporation surfaces, native slicing and property tests of recharge."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from hydromodpy.data.source import Record
from hydromodpy.model.column import Column
from hydromodpy.model.recharge import (
    EtpOptions,
    Native,
    RechargeOptions,
    etp_evaporation,
    etp_rates,
    evaporation_surface,
    native_pieces,
    native_rates,
    one_period_rate,
    recharge_rates,
    routed_evaporation,
    soil_evaporation,
)
from hydromodpy.time import axis, lengths

DAY = 86400.0
MM = 1e-3 / DAY
MONTHS = axis("2003-01-01", "2003-03-31", 1, "month", first_period_steady=True)  # 31, 28, 31 days
TRANSIENT = axis("2003-01-01", "2003-03-31", 1, "month", first_period_steady=False)

COLUMN = Column(
    ground=np.array([10.0, 12.0]),
    top=np.array([10.0, 12.0]),
    botm=np.array([[4.0, 6.0]]),
    idomain=np.array([[1, 1]]),
)


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"enabled": True, "values": 1.0}, [MM] * 3),
        (
            {"enabled": True, "values": [1.0, 2.0, 3.0], "factor": 2.0, "first_clim": "first"},
            [2 * MM, 4 * MM, 6 * MM],
        ),
        (
            {"enabled": True, "values": [1.0, 2.0, 3.0], "factor": 2.0, "first_clim": 1.0},
            [2 * MM, 4 * MM, 6 * MM],
        ),
        ({"enabled": True, "values": [1.0, 2.0, 3.0]}, [(31 + 56 + 93) / 90 * MM, 2 * MM, 3 * MM]),
        (
            {"enabled": True, "values": {0: 3.0, 1: 1.0, 2: 2.0}},
            [(31 * 3 + 28 + 62) / 90 * MM, 1 * MM, 2 * MM],
        ),
        ({"enabled": True, "values": [1.0, 2.0]}, [[MM, 2 * MM]] * 3),
        ({"enabled": True, "values": 1.0, "units": "m/day"}, [1 / DAY] * 3),
        ({"enabled": False, "values": 5.0}, [0.0] * 3),
    ],
)
def test_recharge_rates_scaling_and_steady_rule(options, expected):
    n = 2 if isinstance(expected[0], list) else 1
    rates = recharge_rates(RechargeOptions(**options), MONTHS, n=n).recharge
    assert rates.shape == (3, n)
    for k in range(3):
        np.testing.assert_allclose(rates[k], expected[k], rtol=1e-15)


def test_record_is_averaged_on_periods_then_converted():
    stamps = pd.date_range("2003-01-05", "2003-03-09", freq="D").values.astype("datetime64[s]")
    values = np.concatenate([np.full(27, 1.0), np.full(28, 2.0), np.full(9, 3.0)])
    rec = Record(stamps=stamps, values=values, unit="mm/day", source="file")
    rates = recharge_rates(
        RechargeOptions(enabled=True, first_clim="first"), MONTHS, n=1, record=rec
    ).recharge
    np.testing.assert_allclose(rates[:, 0], [1 * MM, 2 * MM, 3 * MM], rtol=1e-15)


@pytest.mark.parametrize(
    ("options", "recharge", "deficit"),
    [
        (
            {"enabled": True, "values": [-1.0, 2.0, -3.0]},
            [56 / 90 * MM, 2 * MM, 0.0],
            [124 / 90 * MM, 0.0, 3 * MM],
        ),
        (
            {"enabled": True, "values": [1.0, 2.0, 3.0], "first_clim": -2.0},
            [0.0, 2 * MM, 3 * MM],
            [2 * MM, 0.0, 0.0],
        ),
        (
            {"enabled": True, "values": [-1.0, 2.0, -3.0], "first_clim": "first"},
            [0.0, 2 * MM, 0.0],
            [MM, 0.0, 3 * MM],
        ),
    ],
)
def test_negative_rates_split_between_recharge_and_deficit(options, recharge, deficit):
    rates = recharge_rates(RechargeOptions(**options), MONTHS, n=1)
    np.testing.assert_allclose(rates.recharge[:, 0], recharge, rtol=1e-15)
    assert rates.deficit is not None
    np.testing.assert_allclose(rates.deficit[:, 0], deficit, rtol=1e-15)


@settings(max_examples=50, deadline=None)
@given(
    vals=st.lists(
        st.floats(min_value=-50.0, max_value=50.0, allow_nan=False, allow_infinity=False),
        min_size=3,
        max_size=3,
    )
)
def test_negative_to_evt_keeps_recharge_non_negative_and_deficit_carries_the_rest(vals):
    rates = recharge_rates(
        RechargeOptions(enabled=True, values=vals, negative_to_evt=True), TRANSIENT, n=2
    )
    assert np.all(rates.recharge >= 0.0)
    deficit = np.zeros_like(rates.recharge) if rates.deficit is None else rates.deficit
    assert np.all(deficit >= 0.0)
    expected_net = np.broadcast_to(np.asarray(vals, dtype=float)[:, None] * MM, (3, 2))
    np.testing.assert_allclose(rates.recharge - deficit, expected_net, atol=1e-18)


def test_no_recharge_mask_zeroes_lake_cells():
    rates = recharge_rates(
        RechargeOptions(enabled=True, values=[1.0, 2.0, 3.0]),
        MONTHS,
        n=3,
        no_recharge=[False, True, False],
    )
    assert rates.recharge[:, 1].tolist() == [0.0, 0.0, 0.0]
    assert np.all(rates.recharge[:, 0] > 0.0)


@pytest.mark.parametrize(
    ("values", "steady", "first_clim", "durations", "expected"),
    [
        ([1.0, 2.0, 3.0], False, "mean", None, 2.0),
        ([1.0, 2.0, 3.0], True, "first", None, 1.0),
        ([1.0, 2.0, 3.0], False, "mean", [1.0, 2.0, 1.0], 2.0),
    ],
)
def test_one_period_rate(values, steady, first_clim, durations, expected):
    assert one_period_rate(values, steady, first_clim, durations) == expected


def test_one_period_run_collapses_longer_series():
    one = axis("2003-01-01", "2003-01-31", 1, "month")
    assert recharge_rates(RechargeOptions(enabled=True, values=[1.0, 2.0, 3.0]), one, n=1).recharge[
        0, 0
    ] == pytest.approx(2.0 * MM)
    steady = axis("2003-01-01", "2003-01-31", 1, "month", steady=True)
    assert recharge_rates(
        RechargeOptions(enabled=True, values=[1.0, 2.0, 3.0], first_clim="first"), steady, n=1
    ).recharge[0, 0] == pytest.approx(1.0 * MM)


def test_etp_rates_and_evaporation_surfaces():
    etp = etp_rates(EtpOptions(enabled=True, values=[0.2, 0.4, 0.8]), MONTHS, n=1)
    assert etp[0, 0] == pytest.approx((31 * 0.2 + 28 * 0.4 + 31 * 0.8) / 90 * MM, rel=1e-15)
    assert etp[1, 0] == pytest.approx(0.4 * MM, rel=1e-15)

    col = Column(
        ground=np.array([10.0, 12.0, 8.0]),
        top=np.array([10.0, 12.0, 8.0]),
        botm=np.array([[4.0, 6.0, 2.0], [-2.0, 0.0, -4.0]]),
        idomain=np.array([[0, 1, -1], [1, 1, 1]]),
    )
    np.testing.assert_array_equal(evaporation_surface(col, [True, True, True]), [4.0, 12.0, 2.0])
    np.testing.assert_array_equal(evaporation_surface(col, [True, False, False]), [4.0, 12.0, 8.0])

    # Routed deficit without ETP section uses top active cell and 1 m extinction depth.
    ev = etp_evaporation(
        None, np.array([[0.5 * MM, MM, 2 * MM]]), col, None, np.array([False, True, False])
    )
    np.testing.assert_array_equal(ev.rate, [[0.5 * MM, 0.0, 2 * MM]])
    np.testing.assert_array_equal(ev.surface, [4.0, 12.0, 2.0])
    assert ev.depth == 1.0


def test_routed_soil_and_combined_evaporation():
    deficit = np.array([[2 * MM, 0.0], [3 * MM, 0.0]])
    ev = routed_evaporation(deficit, COLUMN, np.array([False, True]), 2.0)
    np.testing.assert_array_equal(ev.rate, [[2 * MM, 0.0], [3 * MM, 0.0]])
    assert ev.depth == 2.0
    assert routed_evaporation(np.zeros((2, 2)), COLUMN, np.zeros(2, bool), 0.0) is None
    assert routed_evaporation(None, COLUMN, np.zeros(2, bool), 2.0) is None

    ev_soil = soil_evaporation(
        np.array([[1.0, 2.0]]),
        COLUMN,
        np.array([False, True]),
        EtpOptions(enabled=True),
        band_depth=4.0,
        drain_active=True,
    )
    np.testing.assert_array_equal(ev_soil.rate, [[1.0, 0.0]])
    np.testing.assert_array_equal(ev_soil.surface, [8.0, 10.0])

    ev_both = etp_evaporation(
        np.array([[1 * MM, 2 * MM]]),
        np.array([[0.5 * MM, 0.0]]),
        COLUMN,
        EtpOptions(enabled=True, surface_offset=2.0, extinction_depth=3.0),
        np.zeros(2, bool),
    )
    np.testing.assert_allclose(ev_both.rate, [[1.5 * MM, 2 * MM]])
    np.testing.assert_array_equal(ev_both.surface, [8.0, 10.0])
    assert ev_both.depth == 3.0


def test_native_rates_and_pieces_conserve_volume():
    t = axis("2003-01-01", "2003-01-04", 2, "day")
    rec = Record(
        stamps=np.array(
            ["2002-12-30", "2002-12-31", "2003-01-02", "2003-01-03"], dtype="datetime64[s]"
        ),
        values=np.array([10.0, 20.0, 7.0, 8.0]),
        unit="mm/day",
        source="f",
    )
    nat = native_rates(rec, t, 1.0)
    assert [str(e)[:10] for e in nat.edges] == [
        "2003-01-01",
        "2003-01-02",
        "2003-01-03",
        "2003-01-05",
    ]
    np.testing.assert_allclose(nat.rates, [20 * MM, 7 * MM, 8 * MM], rtol=1e-15)

    rate, dur, per = native_pieces(nat.edges, nat.rates, lengths(t), t.start)
    assert per.tolist() == [0, 0, 1]
    assert np.dot(rate, dur) == pytest.approx(
        np.dot(nat.rates, np.diff(nat.edges.astype(np.int64))), rel=1e-15
    )

    later = Record(
        stamps=np.array(["2004-02-01", "2004-02-02"], dtype="datetime64[s]"),
        values=np.array([1.0, 2.0]),
        unit="mm/day",
        source="f",
    )
    assert native_rates(later, t, 1.0) is None
