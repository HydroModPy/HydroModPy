"""Recharge and ETP rates per period and cell: steady rule, split, evaporation, native record.

v2: model/forcing/steady_periods.py (first_clim, split_net_recharge, one_period_rate),
model/sinks_sources/recharge.py and etp.py (the sections), solver builders recharge.py and
recharge_etp.py (EVT surface and depth). Expected numbers were computed once with the v2
Python (split rows: rows {-1, 2, -3} mm/day over periods of 31, 28, 31 days). The oracle rows
read the v2 snapshots of example_04, demo_transient, soil_e2e and reservoir_basin_daily.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from hydromodpy.data.source import Record
from hydromodpy.errors import ConfigError, DataError
from hydromodpy.grid import Grid
from hydromodpy.model.column import Column, top_active_layer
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
    period_rates,
    recharge_rates,
    routed_evaporation,
    soil_evaporation,
)
from hydromodpy.time import axis, lengths

DAY = 86400.0
MM = 1e-3 / DAY
MONTHS = axis("2003-01-01", "2003-03-31", 1, "month", first_period_steady=True)  # period 0 steady
ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases/projects"
)
EXAMPLES = Path("/home/bb/.cache/hmp-frozen/74654eb1d/examples/data")


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        # one value for all periods, mm/day to m/s
        ({"enabled": True, "values": 1.0}, [MM] * 3),
        # factor applies to values, one multiplier with the unit
        (
            {"enabled": True, "values": [1.0, 2.0, 3.0], "factor": 2.0, "first_clim": "first"},
            [2 * MM, 4 * MM, 6 * MM],
        ),
        # a number for first_clim is in the unit of the section, times the factor
        (
            {"enabled": True, "values": [1.0, 2.0, 3.0], "factor": 2.0, "first_clim": 1.0},
            [2 * MM, 4 * MM, 6 * MM],
        ),
        # the mean of every period weighted by its length (31, 28, 31 days), steady period 0
        ({"enabled": True, "values": [1.0, 2.0, 3.0]}, [(31 + 56 + 93) / 90 * MM, 2 * MM, 3 * MM]),
        # a table states every period
        (
            {"enabled": True, "values": {0: 3.0, 1: 1.0, 2: 2.0}},
            [(31 * 3 + 28 + 62) / 90 * MM, 1 * MM, 2 * MM],
        ),
        # one value per cell, spread on every period
        ({"enabled": True, "values": [1.0, 2.0]}, [[MM, 2 * MM]] * 3),
        # another unit
        ({"enabled": True, "values": 1.0, "units": "m/day"}, [1 / DAY] * 3),
        ({"enabled": False, "values": 5.0}, [0.0] * 3),
    ],
)
def test_period_rates(options, expected):
    n = 2 if isinstance(expected[0], list) else 1
    rates = period_rates(RechargeOptions(**options), MONTHS, n=n)
    assert rates.shape == (3, n)
    for k in range(3):
        np.testing.assert_allclose(rates[k], expected[k], rtol=1e-15)


def test_a_record_is_aligned_on_the_periods_then_converted():
    # daily record, the three monthly periods take their samples' mean, then the unit
    stamps = pd.date_range("2003-01-05", "2003-03-09", freq="D").values.astype("datetime64[s]")
    values = np.concatenate([np.full(27, 1.0), np.full(28, 2.0), np.full(9, 3.0)])
    rec = Record(stamps=stamps, values=values, unit="mm/day", source="file")
    rates = period_rates(RechargeOptions(enabled=True, first_clim="first"), MONTHS, n=1, record=rec)
    assert rates[0, 0] == pytest.approx(1.0 * MM, rel=1e-15)  # steady, first_clim first
    assert rates[1, 0] == pytest.approx(2.0 * MM, rel=1e-15)
    assert rates[2, 0] == pytest.approx(3.0 * MM, rel=1e-15)


@pytest.mark.parametrize(
    ("options", "recharge", "deficit"),
    [
        # v2 split_net_recharge, rows {-1, 2, -3} mm/day, mean over periods of 31, 28, 31 days
        (
            {"enabled": True, "values": [-1.0, 2.0, -3.0]},
            [56 / 90 * MM, 2 * MM, 0.0],
            [124 / 90 * MM, 0.0, 3 * MM],
        ),
        # a negative number first_clim gives a steady deficit even with no negative rate
        (
            {"enabled": True, "values": [1.0, 2.0, 3.0], "first_clim": -2.0},
            [0.0, 2 * MM, 3 * MM],
            [2 * MM, 0.0, 0.0],
        ),
        # first_clim first on each part
        (
            {"enabled": True, "values": [-1.0, 2.0, -3.0], "first_clim": "first"},
            [0.0, 2 * MM, 0.0],
            [MM, 0.0, 3 * MM],
        ),
    ],
)
def test_the_negative_rates_are_split(options, recharge, deficit):
    rates = recharge_rates(RechargeOptions(**options), MONTHS, n=1)
    np.testing.assert_allclose(rates.recharge[:, 0], recharge, rtol=1e-15)
    assert rates.deficit is not None
    np.testing.assert_allclose(rates.deficit[:, 0], deficit, rtol=1e-15)


def test_the_lake_cells_receive_no_recharge():
    rates = recharge_rates(
        RechargeOptions(enabled=True, values=[1.0, 2.0, 3.0]),
        MONTHS,
        n=3,
        no_recharge=[False, True, False],
    )
    assert rates.recharge[:, 1].tolist() == [0.0, 0.0, 0.0]
    assert rates.recharge[:, 0].tolist() != [0.0] * 3


@pytest.mark.parametrize(
    ("values", "steady", "first_clim", "durations", "expected"),
    [
        ([1.0, 2.0, 3.0], False, "mean", None, 2.0),  # v2 one_period_rate
        ([1.0, 2.0, 3.0], True, "first", None, 1.0),
        ([1.0, 2.0, 3.0], False, "mean", [1.0, 2.0, 1.0], 2.0),
    ],
)
def test_one_period_rate(values, steady, first_clim, durations, expected):
    assert one_period_rate(values, steady, first_clim, durations) == expected


def test_a_one_period_run_reads_a_longer_record():
    one = axis("2003-01-01", "2003-01-31", 1, "month")
    rates = period_rates(RechargeOptions(enabled=True, values=[1.0, 2.0, 3.0]), one, n=1)
    assert rates[0, 0] == pytest.approx(2.0 * MM, rel=1e-15)
    steady = axis("2003-01-01", "2003-01-31", 1, "month", steady=True)
    rates = period_rates(
        RechargeOptions(enabled=True, values=[1.0, 2.0, 3.0], first_clim="first"), steady, n=1
    )
    assert rates[0, 0] == pytest.approx(1.0 * MM, rel=1e-15)


def test_etp_rates_clip_and_first_clim():
    etp = etp_rates(EtpOptions(enabled=True, values=[0.2, 0.4, 0.8]), MONTHS, n=1)
    # steady period 0 takes the perlen weighted mean
    assert etp[0, 0] == pytest.approx((31 * 0.2 + 28 * 0.4 + 31 * 0.8) / 90 * MM, rel=1e-15)
    assert etp[1, 0] == pytest.approx(0.4 * MM, rel=1e-15)


COLUMN = Column(
    ground=np.array([10.0, 12.0]),
    top=np.array([10.0, 12.0]),
    botm=np.array([[4.0, 6.0]]),
    idomain=np.array([[1, 1]]),
)


def test_the_evaporation_surface_is_the_top_of_the_top_active_cell():
    col = Column(
        ground=np.array([10.0, 12.0, 8.0]),
        top=np.array([10.0, 12.0, 8.0]),
        botm=np.array([[4.0, 6.0, 2.0], [-2.0, 0.0, -4.0]]),
        idomain=np.array([[0, 1, -1], [1, 1, 1]]),
    )
    # cell 0: layer 0 inactive, top active is layer 1, its top is botm[0] = 4
    # cell 2: pass-through on top, active layer 1, top = botm[0] = 2; keep False reads the model top
    np.testing.assert_array_equal(evaporation_surface(col, [True, True, True]), [4.0, 12.0, 2.0])
    np.testing.assert_array_equal(evaporation_surface(col, [True, False, False]), [4.0, 12.0, 8.0])


def test_the_routed_deficit_becomes_an_evaporation():
    deficit = np.array([[2 * MM, 0.0], [3 * MM, 0.0]])
    ev = routed_evaporation(deficit, COLUMN, np.array([False, True]), 2.0)
    np.testing.assert_array_equal(ev.rate, [[2 * MM, 0.0], [3 * MM, 0.0]])
    np.testing.assert_array_equal(ev.surface, [10.0, 12.0])
    assert ev.depth == 2.0
    assert routed_evaporation(np.zeros((2, 2)), COLUMN, np.zeros(2, bool), 0.0) is None
    assert routed_evaporation(None, COLUMN, np.zeros(2, bool), 2.0) is None


def test_the_soil_evaporation_surface_is_the_drain_level():
    rate = np.array([[1.0, 2.0]])
    ev = soil_evaporation(rate, COLUMN, np.array([False, True]), EtpOptions(enabled=True))
    np.testing.assert_array_equal(ev.rate, [[1.0, 0.0]])
    np.testing.assert_array_equal(ev.surface, [10.0, 12.0])  # offset 0 under the soil
    assert ev.depth == 2.0
    ev = soil_evaporation(
        rate, COLUMN, np.zeros(2, bool), EtpOptions(enabled=True), band_depth=4.0, drain_active=True
    )
    np.testing.assert_array_equal(ev.surface, [8.0, 10.0])  # half the drain band
    ev = soil_evaporation(
        rate, COLUMN, np.zeros(2, bool), EtpOptions(enabled=True, surface_offset=0.5)
    )
    np.testing.assert_array_equal(ev.surface, [9.5, 11.5])


def test_the_etp_evaporation_adds_the_deficit_on_the_offset_surface():
    etp = np.array([[1 * MM, 2 * MM]])
    deficit = np.array([[0.5 * MM, 0.0]])
    ev = etp_evaporation(
        etp,
        deficit,
        COLUMN,
        EtpOptions(enabled=True, surface_offset=2.0, extinction_depth=3.0),
        np.zeros(2, bool),
    )
    np.testing.assert_allclose(ev.rate, [[1.5 * MM, 2 * MM]])
    np.testing.assert_array_equal(ev.surface, [8.0, 10.0])
    assert ev.depth == 3.0
    # the skip cells carry no rate
    ev = etp_evaporation(etp, None, COLUMN, EtpOptions(enabled=True), np.array([True, False]))
    np.testing.assert_array_equal(ev.rate, [[0.0, 2 * MM]])
    assert etp_evaporation(None, None, COLUMN, None, np.zeros(2, bool)) is None


def test_without_an_etp_section_the_deficit_is_routed_on_the_top_active_cell():
    # v2 build_evt_array_stress_period_data: the deficit-only EVTA surface is evt_surface,
    # the top of the top active cell, with the fixed 1 m extinction depth; the skip cells
    # carry no rate and read the model top
    col = Column(
        ground=np.array([10.0, 12.0, 8.0]),
        top=np.array([10.0, 12.0, 8.0]),
        botm=np.array([[4.0, 6.0, 2.0], [-2.0, 0.0, -4.0]]),
        idomain=np.array([[0, 1, -1], [1, 1, 1]]),
    )
    deficit = np.array([[0.5 * MM, MM, 2 * MM]])
    ev = etp_evaporation(None, deficit, col, None, np.array([False, True, False]))
    np.testing.assert_array_equal(ev.rate, [[0.5 * MM, 0.0, 2 * MM]])
    np.testing.assert_array_equal(ev.surface, [4.0, 12.0, 2.0])  # cell 1 skipped: model top
    assert ev.depth == 1.0


def test_native_rates_cuts_the_record_to_the_window():
    # v2 native._cut_to_window on the same record: the last step before the window moves its
    # edge to the window start, the last edge is the run end
    t = axis("2003-01-01", "2003-01-04", 1, "day")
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
    later = Record(
        stamps=np.array(["2004-02-01", "2004-02-02"], dtype="datetime64[s]"),
        values=np.array([1.0, 2.0]),
        unit="mm/day",
        source="f",
    )
    assert native_rates(later, t, 1.0) is None


def test_native_pieces_cut_the_steps_on_the_period_edges():
    t = axis("2003-01-01", "2003-01-04", 2, "day")  # two periods of two days
    nat = Native(
        edges=np.array(
            ["2003-01-01", "2003-01-02", "2003-01-03", "2003-01-05"], dtype="datetime64[s]"
        ),
        rates=np.array([1.0, 2.0, 3.0]),
    )
    rate, dur, per = native_pieces(nat.edges, nat.rates, lengths(t), t.start)
    np.testing.assert_array_equal(rate, [1.0, 2.0, 3.0])
    np.testing.assert_array_equal(dur, [DAY, DAY, 2 * DAY])
    np.testing.assert_array_equal(per, [0, 0, 1])


# -- oracle rows -----------------------------------------------------------------------------


def _npz(path: Path) -> dict:
    if not path.exists():
        pytest.skip(f"the oracle snapshot {path} is not here")
    z = np.load(path, allow_pickle=False)
    return {k.replace("|", "/"): z[k] for k in z.files}


def test_oracle_example_04_first_clim_first_monthly_record():
    snap = ORACLE / "example_04/nancon_intermittence_mf6"
    inp = _npz(snap / "inputs.npz")
    csv = EXAMPLES / "recharge/recharge_custom_NANCON_20000101_20021231_M.csv"
    if not csv.exists():
        pytest.skip("the v2 examples are not here")
    frame = pd.read_csv(csv)
    rec = Record(
        stamps=pd.DatetimeIndex(frame["datetime"]).values.astype("datetime64[s]"),
        values=frame["value"].to_numpy(float),
        unit="mm/day",
        source="file",
    )
    t = axis("2000-01-01", "2002-12-31", 1, "month", first_period_steady=True)
    rates = recharge_rates(
        RechargeOptions(enabled=True, first_clim="first"), t, n=27004, record=rec
    )
    keys = sorted(int(k.rsplit("/", 1)[1]) for k in inp if k.startswith("mf6/gwf6/rcha/recharge/"))
    for k in range(36):
        last = max(j for j in keys if j <= k)  # a dropped period equals the previous one
        want = inp[f"mf6/gwf6/rcha/recharge/{last}"]
        got = np.array(
            [float(format(x, ".16g")) for x in rates.recharge[k]]
        )  # flopy writes 16 digits
        assert np.array_equal(want, got), f"period {k}"
    assert rates.deficit is None


@pytest.mark.parametrize("run", ["demo_transient", "demo_etp"])
def test_oracle_demo_nwt_rch(run):
    snap = ORACLE / f"demo_transient/{run}"
    inp = _npz(snap / "inputs.npz")
    cfg = (snap / "config.toml").read_text()
    import tomllib

    doc = tomllib.loads(cfg)
    values = doc["flow"]["sinks_sources"]["recharge"]["values"]
    t = axis("2000-01-01", "2000-12-31", 1, "month", first_period_steady=True)
    got = period_rates(RechargeOptions(enabled=True, values=values), t, n=400)
    want = inp["nwt/RCH/rech"]  # (12, 1, 20, 20) float32
    cast = np.array([[float(format(np.float32(x), ".6E")) for x in row] for row in got], np.float32)
    assert np.array_equal(want, cast.reshape(12, 1, 20, 20))


def test_oracle_demo_etp_evt():
    snap = ORACLE / "demo_transient/demo_etp"
    inp = _npz(snap / "inputs.npz")
    import tomllib

    doc = tomllib.loads((snap / "config.toml").read_text())
    ss = doc["flow"]["sinks_sources"]
    t = axis("2000-01-01", "2000-12-31", 1, "month", first_period_steady=True)
    er = etp_rates(EtpOptions(enabled=True, values=ss["etp"]["values"]), t, n=400)
    cast = np.array([[float(format(np.float32(x), ".6E")) for x in row] for row in er], np.float32)
    assert np.array_equal(inp["nwt/EVT/evtr"], cast.reshape(12, 1, 20, 20))
    top = inp["nwt/DIS/top"].astype(np.float64).reshape(-1)
    surf = np.broadcast_to(
        (top.reshape(20, 20) - 2.0).astype(np.float32)[None, None], (12, 1, 20, 20)
    )
    assert np.array_equal(inp["nwt/EVT/surf"], surf)
    assert np.all(inp["nwt/EVT/exdp"] == np.float32(2.0))


def test_oracle_soil_e2e_grid_on_cells_and_evta():
    from hydromodpy.model import climate

    snap = ORACLE / "soil_e2e/soil_replay"
    inp, fld, mesh = _npz(snap / "inputs.npz"), _npz(snap / "fields.npz"), _npz(snap / "mesh.npz")
    grid = Grid(
        vertices=mesh["vertices"],
        cells=mesh["connectivity"].astype(np.int64),
        centres=mesh["centers"],
        engine="regular",
    )
    col = Column(
        ground=inp["hmp/ground/ground"],
        top=inp["mf6/soil_replay/gwf6/disv/top"],
        botm=inp["mf6/soil_replay/gwf6/disv/botm"],
        idomain=inp["mf6/soil_replay/gwf6/disv/idomain"],
    )
    t = axis("2001-01-01", "2001-04-10", 1, "day")
    g = climate.Gridded(
        stamps=fld["forcing/soil/timestamps"].astype("datetime64[ns]").astype("datetime64[s]"),
        x=np.array([250.0, 750.0]),
        y=np.array([250.0, 750.0]),
        values=fld["forcing/recharge_recharge"],
        crs="EPSG:2154",
        source="soil",
    )
    cells = climate.grids_on_cells([g], t, grid, "nearest")
    rates = recharge_rates(
        RechargeOptions(enabled=True, soil={"ru": 150.0}), t, n=grid.n_cells, cells=cells
    )
    keys = sorted(
        int(k.rsplit("/", 1)[1]) for k in inp if k.startswith("mf6/soil_replay/gwf6/rcha/recharge/")
    )
    for k in range(100):
        last = max(j for j in keys if j <= k)
        assert np.array_equal(
            inp[f"mf6/soil_replay/gwf6/rcha/recharge/{last}"], rates.recharge[k]
        ), f"period {k}"
    ev = soil_evaporation(
        np.zeros((100, grid.n_cells)), col, np.zeros(grid.n_cells, bool), EtpOptions(enabled=True)
    )
    assert np.array_equal(inp["mf6/soil_replay/gwf6/evta/surface/0"], ev.surface)
    assert float(np.unique(inp["mf6/soil_replay/gwf6/evta/depth/0"])[0]) == ev.depth
    assert float(np.abs(inp["mf6/soil_replay/gwf6/evta/rate/0"]).max()) == 0.0


def test_oracle_cheze_valley_evta_is_the_deficit_on_the_top_active_cell():
    # cheze_valley routes its recharge deficit to EVTA with no [etp] section: the v2
    # build_evt_array_stress_period_data puts the surface on the top of the top active
    # cell and the extinction depth at 1.0, not 2 m under the model top
    snap = ORACLE / "cheze_valley/cheze_valley"
    inp = _npz(snap / "inputs.npz")
    col = Column(
        # Column.top is the mesh top (the ground sidecar), not the raised DISV top
        ground=inp["hmp/ground/ground"],
        top=inp["hmp/ground/ground"],
        botm=inp["mf6/gwf6/disv/botm"],
        idomain=inp["mf6/gwf6/disv/idomain"],
    )
    surf, rate, depth = (
        inp["mf6/gwf6/evta/surface/0"],
        inp["mf6/gwf6/evta/rate/0"],
        inp["mf6/gwf6/evta/depth/0"],
    )
    layer = top_active_layer(col.idomain)
    tops = np.vstack([col.top[None, :], col.botm[:-1]])
    cell_top = np.where(layer < 0, np.nan, tops[np.maximum(layer, 0), np.arange(layer.size)])
    wet = rate > 0.0
    assert wet.any()
    assert np.array_equal(surf[wet], cell_top[wet])
    assert float(np.unique(depth)[0]) == 1.0
    assert not np.array_equal(surf[wet], col.top[wet] - 2.0)  # the old offset-2 m surface


def test_oracle_reservoir_basin_daily_native():
    snap = ORACLE / "reservoir_basin_daily/basin_5d"
    fld = _npz(snap / "fields.npz")
    ts = (
        fld["forcing/recharge/BASIN_5D/timestamps"].astype("datetime64[ns]").astype("datetime64[s]")
    )
    rec = Record(
        stamps=ts, values=fld["forcing/recharge/BASIN_5D/values"], unit="mm/day", source="file"
    )
    t = axis("2003-01-01", "2003-01-20", 5, "day", first_period_steady=True)
    nat = native_rates(rec, t, 1.0)
    assert np.array_equal(nat.edges, np.concatenate([ts, [np.datetime64("2003-01-21", "s")]]))
    np.testing.assert_allclose(
        nat.rates, fld["forcing/recharge/BASIN_5D/values"] * MM, rtol=0, atol=0
    )
    rate, dur, per = native_pieces(nat.edges, nat.rates, lengths(t), t.start)
    assert per.tolist() == [0] * 5 + [1] * 5 + [2] * 5 + [3] * 5
    np.testing.assert_array_equal(dur, np.full(20, DAY))
    np.testing.assert_array_equal(rate, nat.rates)
