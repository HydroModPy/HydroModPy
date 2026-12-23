"""The rivers of the MODFLOW 6 solver (SFR), and the water moved to them (MVR).

The written records are read back from flopy and compared with the `Model`. Then two laws on small
real runs: a downstream reach receives the outflow its upstream reach routes, and the mover takes
from the provider exactly what it gives to the receiver, a FACTOR share of the available flow.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from hydromodpy.errors import SolverError
from hydromodpy.model.streams import ReachNetwork, diversion_records, resolve_network
from hydromodpy.model.streams_options import ReachNetworkOptions
from hydromodpy.solvers.modflow6.lakes import write_lakes
from hydromodpy.solvers.modflow6.options import Options
from hydromodpy.solvers.modflow6.packages import write_transfers
from hydromodpy.solvers.modflow6.streams import sfr_diversion_rows, sfr_period_rows, write_streams
from hydromodpy.time import TimeAxis
from tests.small_lakes_and_streams import (
    base_model,
    gwf_of,
    one_network,
    plain_column,
    row_grid,
    sfr_model,
    small_model,
    solve_model,
    two_periods,
)

# --- the written records ----------------------------------------------------------------------


def test_a_constant_forcing_is_one_row_per_reach_in_period_0():
    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    time = TimeAxis(
        start=t0,
        ends=t0 + np.arange(1, 4, dtype="timedelta64[D]"),
        steady=np.zeros(3, dtype=bool),
        nstp=np.ones(3, dtype=np.int64),
        tsmult=np.ones(3),
    )
    rain = np.tile([1.0e-9, 2.0e-9], (3, 1))
    net = SimpleNamespace(n=2, inflow=None, runoff=None, rainfall=rain, evaporation=None)
    rows, series = sfr_period_rows(net, time, mode="inline", ts6_min_periods=1000)
    assert series == []
    assert rows == {0: [[0, "rainfall", 1.0e-9], [1, "rainfall", 2.0e-9]]}


def test_a_transient_forcing_writes_one_row_per_period_and_reach():
    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    nper = 4
    time = TimeAxis(
        start=t0,
        ends=t0 + np.arange(1, nper + 1, dtype="timedelta64[D]"),
        steady=np.zeros(nper, dtype=bool),
        nstp=np.ones(nper, dtype=np.int64),
        tsmult=np.ones(nper),
    )
    rain = np.arange(12, dtype=float).reshape(nper, 3) * 1.0e-9
    net = SimpleNamespace(n=3, inflow=None, runoff=None, rainfall=rain, evaporation=None)
    rows, series = sfr_period_rows(net, time, mode="inline", ts6_min_periods=1000)
    assert series == []
    got = {(kper, r[0]): r[2] for kper, period in rows.items() for r in period}
    assert got == {(k, j): rain[k, j] for k in range(nper) for j in range(3)}


def test_write_streams_refuses_several_networks(scratch: Path):
    model = small_model(rivers=(one_network(), one_network()))
    with pytest.raises(SolverError) as err:
        write_streams(gwf_of(scratch), model, "m", Options())
    assert err.value.code == "E405"


def test_a_river_without_a_lake_writes_no_lake_package(scratch: Path):
    gwf = gwf_of(scratch, nper=2)
    model = sfr_model(None)
    assert write_lakes(gwf, model, "m", Options()) is None
    assert write_streams(gwf, model, "m", Options()) is not None
    write_transfers(gwf, model)
    assert gwf.get_package("SFR") is not None
    assert gwf.get_package("LAK") is None
    assert gwf.get_package("MVR") is None


def test_the_sfr_records_are_the_network_of_the_model(scratch: Path):
    net = sfr_model(None).rivers[0]
    net = replace(net, rbth=np.array([1.2, 1.4]), ustrf=np.array([1.0, 0.8]))
    gwf = gwf_of(scratch, nper=2)
    write_streams(gwf, replace(sfr_model(None), rivers=(net,)), "m", Options())
    sfr = gwf.get_package("SFR")
    rows = sfr.packagedata.get_data()
    for column in ("rlen", "rwid", "rgrd", "rtp", "rbth", "rhk", "man", "ustrf"):
        assert rows[column].tolist() == getattr(net, column).tolist(), column
    assert [tuple(c) for c in rows["cellid"].tolist()] == [(0, 3), (0, 4)]
    # an upstream reach is positive, a downstream one negative (-1 is reach 1, 0-based)
    connections = sfr.connectiondata.get_data()
    assert [int(v) for v in list(connections[0])[1:] if v is not None] == [-1]
    assert [int(v) for v in list(connections[1])[1:] if v is not None] == [0]


def test_the_stream_observations_carry_what_the_reader_reads(scratch: Path):
    model = small_model(rivers=(one_network(),))
    sfr_meta = write_streams(gwf_of(scratch), model, "m", Options())
    assert sfr_meta["obs_file"] == "m.sfr.obs.bin"
    assert sfr_meta["network_id"] == "net0"
    assert [e["quantity"] for e in sfr_meta["entries"]] == [
        "stage",
        "depth",
        "downstream_flow",
        "ext_inflow",
        "ext_outflow",
        "runoff",
        "gw_exchange",
    ]
    assert sfr_meta["reaches"] == [
        {
            "ifno": 0,
            "layer": 0,
            "cell2d": 0,
            "rlen": 10.0,
            "rwid": 2.0,
            "rgrd": 0.01,
            "rtp": 9.0,
            "rbth": 1.0,
            "rhk": 1e-5,
            "manning": 0.035,
            "strahler": 1,
            "ustrf": 1.0,
            "downstream": [],
        }
    ]


# --- the laws on real MODFLOW 6 runs ----------------------------------------------------------


@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.allow_subprocess
def test_a_downstream_reach_receives_the_outflow_of_its_upstream_reach(scratch: Path):
    """Without a mover, what reach 0 routes downstream arrives at reach 1 (minus the reach
    leakage to the aquifer, which the gw exchange carries)."""
    from hydromodpy.solvers.modflow6 import results as mf6_read

    sim = solve_model(sfr_model(None), scratch)
    header, obs = mf6_read.read_obs(sim.folder / "model.sfr.obs.bin")
    col = {name: i for i, name in enumerate(header)}
    for row in obs:
        routed = -float(row[col["R0_DOWNSTREAM_FLOW"]])
        arrived = -float(row[col["R1_EXT_OUTFLOW"]]) + float(row[col["R1_GW_EXCHANGE"]])
        assert routed == pytest.approx(arrived, rel=1e-3)


@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.allow_subprocess
@pytest.mark.parametrize("factor", [1.0, 0.5])
def test_the_mover_moves_exactly_what_it_takes(scratch: Path, factor: float):
    """The receiver gets exactly the provider's to-mvr, a FACTOR share of the flow the
    provider routes downstream."""
    from hydromodpy.solvers.modflow6 import results as mf6_read

    sim = solve_model(sfr_model(factor), scratch)
    header, obs = mf6_read.read_obs(sim.folder / "model.sfr.obs.bin")
    col = {name: i for i, name in enumerate(header)}
    for row in obs:
        taken = -float(row[col["R0_TO_MVR"]])
        delivered = float(row[col["R1_FROM_MVR"]])
        available = -float(row[col["R0_DOWNSTREAM_FLOW"]])
        assert delivered == pytest.approx(taken, rel=1e-9)  # what is taken is delivered
        assert taken == pytest.approx(factor * available, rel=1e-3)  # the FACTOR share


# --- diversions -------------------------------------------------------------------------------


SPLIT_INFLOW_M3_S = 5.0e-2


def split_network(cprior: str, divflow: float) -> ReachNetwork:
    """Reach 1 feeds the main reach 2 and, by one diversion, the branch 3; no aquifer cell."""
    reach = {"length": 10.0, "width": 2.0, "slope": 0.01, "top": 9.0}
    options = ReachNetworkOptions.model_validate(
        {
            "connected_to_aquifer": False,
            "reaches": [
                {**reach, "downstream": [2, 3]},
                {**reach, "upstream": [1]},
                {**reach, "upstream": [1], "upstream_fraction": 0.0},
            ],
            "diversions": [{"reach": 1, "to_reach": 3, "rule": cprior.lower(), "value": divflow}],
        }
    )
    grid = row_grid()
    net = resolve_network(grid, plain_column(grid), options, name="net0", location="t")
    records = diversion_records(options, net, two_periods(), Path("."), location="t")
    inflow = np.tile([SPLIT_INFLOW_M3_S, 0.0, 0.0], (2, 1))
    return replace(net, inflow=inflow, **records)


# (rule, divflow, the flow of the branch): a share of the 0.05 m3/s of reach 1, or at most divflow
DIVERSIONS = [
    pytest.param("FRACTION", 0.3, 0.3 * SPLIT_INFLOW_M3_S, id="share"),
    pytest.param("UPTO", 0.02, 0.02, id="upto below the flow"),
    pytest.param("UPTO", 1.0, SPLIT_INFLOW_M3_S, id="upto capped by the flow"),
]


@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.allow_subprocess
@pytest.mark.parametrize(("cprior", "divflow", "diverted"), DIVERSIONS)
def test_a_diversion_splits_the_flow_and_the_stream_budget_closes(
    scratch: Path, cprior: str, divflow: float, diverted: float
):
    from hydromodpy.solvers.modflow6 import results as mf6_read

    grid = row_grid()
    model = base_model(grid, plain_column(grid), rivers=(split_network(cprior, divflow),))
    sim = solve_model(model, scratch)
    header, obs = mf6_read.read_obs(sim.folder / "model.sfr.obs.bin")
    col = {name: i for i, name in enumerate(header)}
    for row in obs:
        entered = float(row[col["R0_EXT_INFLOW"]])
        branch = -float(row[col["R2_EXT_OUTFLOW"]])
        main = -float(row[col["R1_EXT_OUTFLOW"]])
        assert branch == pytest.approx(diverted, rel=1e-6)
        assert main + branch == pytest.approx(entered, rel=1e-6)


def test_a_diversion_flow_gets_a_period_row_only_when_it_changes():
    net = replace(
        one_network(),
        diversion_source=np.array([0, 0]),
        diversion_target=np.array([1, 2]),
        diversion_rule=np.array(["UPTO", "FRACTION"]),
        diversion_flow=np.array([[0.1, 0.5], [0.1, 0.5], [0.2, 0.5]]),
    )
    declared, count, rows = sfr_diversion_rows(net)
    assert declared == [[0, 0, 1, "UPTO"], [0, 1, 2, "FRACTION"]]
    assert count == {0: 2}
    assert rows == {
        0: [[0, "diversion", 0, 0.1], [0, "diversion", 1, 0.5]],
        2: [[0, "diversion", 0, 0.2]],
    }
