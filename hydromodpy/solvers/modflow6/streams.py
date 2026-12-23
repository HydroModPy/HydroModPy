"""SFR: the rivers of the `Model`, cut in reaches, written for MODFLOW 6.

SFR routes the water from each reach to the next one downstream. The depth d (m) of a reach comes
from its flow Q (m3/s) by the law of Manning for a wide channel,

    Q = width * d^(5/3) * sqrt(slope) / n

and the reach exchanges q = rhk * length * width / rbth * (head - stage), m3/s, with its cell, rhk
(m/s) and rbth (m) being the conductivity and the thickness of its bed. A reach without a cell
only routes. With `storage`, the water in the channel counts in the balance of the reach.

`write_streams` writes the package with its diversions, its observations and the series of its
forcings. A model with a river and no lake needs this file alone. The water a reach receives from
a lake or a drain is a transfer (MVR), written in `packages.py`. Units are SI, as in the Model.
Reference: the MODFLOW 6 input-output guide, package GWF-SFR.
"""

from __future__ import annotations

import numpy as np

from hydromodpy.errors import SolverError
from hydromodpy.model import Model
from hydromodpy.model.streams import forcing_targets
from hydromodpy.solvers.modflow6.time_series import (
    MAX_TS6_NAME_LEN,
    Ts6Series,
    attach_time_series,
    changed_rows,
    times_and_values,
    use_ts6,
)
from hydromodpy.time import TimeAxis

SFR_SCALAR_OBSTYPES = (
    ("stage", "stage"),
    ("depth", "depth"),
    ("downstream-flow", "downstream_flow"),
    ("ext-inflow", "ext_inflow"),
    ("ext-outflow", "ext_outflow"),
    ("runoff", "runoff"),
)
"""The per-reach scalar SFR observation types, mapped to their series name."""

SFR_FORCINGS = ("inflow", "runoff", "rainfall", "evaporation")
"""The SFR period keywords."""

_TS6_KEYWORD_TAGS = {"inflow": "in", "runoff": "ro", "rainfall": "rain", "evaporation": "evap"}


def write_streams(gwf, model: Model, name: str, options) -> dict | None:
    """The SFR package, its OBS6 file and its TS6 file, None without a network.

    Returns what the reader of the run needs: the observations and the reach geometry.

    Parameters
    ----------
    gwf : flopy.mf6.ModflowGwf
        Flow model that receives the SFR package. Set in `solvers.modflow6.packages.assemble`.
    model : Model
        Model of the run.
    name : str
        Name of the run, the stem of the SFR files.
    options : Options
        Options of the flow solver, from `[solver]`.

    Returns
    -------
    dict | None
        Observation file, network id, observation entries and reach geometry, None without a
        network.

    Raises
    ------
    SolverError
        When the model has more than one network.
    """
    import flopy

    rivers = list(model.rivers)
    if len(rivers) > 1:
        raise SolverError(
            "sfr declares several networks; one SFR network per model is supported "
            "(merge the networks or split the model).",
            code="E405",
        )
    if not rivers:
        return None
    net = rivers[0]
    has_mover = any(t.from_kind == "reach" or t.to_kind == "reach" for t in model.transfers)
    route_drainage = any(t.from_kind == "drain" for t in model.transfers)
    diversions, diversion_count, diversion_rows = sfr_diversion_rows(net)
    packagedata = []
    connectiondata = []
    for ifno in range(net.n):
        layer, cell = int(net.layer[ifno]), int(net.cell[ifno])
        upstream = net.up_val[net.up_ptr[ifno] : net.up_ptr[ifno + 1]]
        downstream = net.down_val[net.down_ptr[ifno] : net.down_ptr[ifno + 1]]
        packagedata.append(
            [
                ifno,
                (layer, cell) if layer >= 0 else (-1, -1),
                float(net.rlen[ifno]),
                float(net.rwid[ifno]),
                float(net.rgrd[ifno]),
                float(net.rtp[ifno]),
                float(net.rbth[ifno]),
                float(net.rhk[ifno]),
                float(net.man[ifno]),
                int(upstream.size + downstream.size),
                float(net.ustrf[ifno]),
                diversion_count.get(ifno, 0),
            ]
        )
        connectiondata.append([ifno, *(int(u) for u in upstream), *(-int(d) for d in downstream)])
    perioddata, ts_series = sfr_period_rows(
        net,
        model.time,
        mode=options.forcing_mode,
        ts6_min_periods=options.ts6_min_periods,
    )
    for kper, rows in diversion_rows.items():
        perioddata.setdefault(kper, []).extend(rows)
    args = {
        "nreaches": net.n,
        "packagedata": packagedata,
        "connectiondata": connectiondata,
        "time_conversion": 1.0,
        "length_conversion": 1.0,
        "save_flows": True,
        "print_flows": False,
        "budget_filerecord": f"{name}.sfr.cbc",
    }
    # One Picard sweep routes reaches that are numbered downstream. This does not hold when
    # MVR sends drain water into the reaches: the mover inflow then changes once per outer
    # iteration, creeps and fails to converge, so the MODFLOW 6 default stays.
    sweeps = options.surface_water.river_sweeps
    if sweeps is None and net.downstream_increasing and not route_drainage:
        sweeps = 1
    if sweeps is not None:
        args["maximum_picard_iterations"] = sweeps
    if (iterations := options.surface_water.river_iterations) is not None:
        args["maximum_iterations"] = iterations
    if (change := options.surface_water.river_depth_change) is not None:
        args["maximum_depth_change"] = change
    if options.ats and options.time_steps.river_courant is not None:
        args["ats_courant"] = options.time_steps.river_courant
    if diversions:
        args["diversions"] = diversions
    if perioddata:
        args["perioddata"] = perioddata
    if has_mover:
        args["mover"] = True
    if stores_water(model):
        args["storage"] = True
    sfr = flopy.mf6.ModflowGwfsfr(gwf, pname="SFR", **args)
    if ts_series:
        attach_time_series(sfr, ts_series, filename=f"{name}.sfr.ts")
    obs_file = f"{name}.sfr.obs.bin"
    obslist, entries = _sfr_obs(net, has_mover=has_mover)
    sfr.obs.initialize(
        filename=f"{name}.sfr.obs",
        digits=10,
        print_input=False,
        continuous={(obs_file, "binary"): obslist},
    )
    lengths_keys = ("rlen", "rwid", "rgrd", "rtp", "rbth", "rhk", "manning", "ustrf")
    lengths_arrays = (net.rlen, net.rwid, net.rgrd, net.rtp, net.rbth, net.rhk, net.man, net.ustrf)
    reaches = []
    for ifno in range(net.n):
        connected = int(net.layer[ifno]) >= 0
        reaches.append(
            {
                "ifno": ifno,
                "layer": int(net.layer[ifno]) if connected else None,
                "cell2d": int(net.cell[ifno]) if connected else None,
                "strahler": int(net.strahler[ifno]),
                "downstream": [int(d) for d in net.downstream_of(ifno)],
                **{k: float(a[ifno]) for k, a in zip(lengths_keys, lengths_arrays, strict=True)},
            }
        )
    return {
        "obs_file": obs_file,
        "network_id": str(net.name),
        "entries": entries,
        "reaches": reaches,
    }


# --- the forcings and the diversions of each period ---------------------------------------------


def sfr_period_rows(
    net, time: TimeAxis, *, mode: str, ts6_min_periods: int
) -> tuple[dict[int, list], list[Ts6Series]]:
    """The SFR PERIOD rows and TS6 series, per forcing keyword and per target reach.

    Parameters
    ----------
    net : ReachNetwork
        River network with its forcings, from `model.streams.resolve_network`.
    time : TimeAxis
        Time axis of the Model. From `Model.time`.
    mode : str
        "inline", "ts6" or "auto", the `forcing_mode` of `[solver]`.
    ts6_min_periods : int
        Periods above which "auto" writes TS6 series, from `[solver]`.

    Returns
    -------
    rows : dict[int, list]
        PERIOD rows by period number.
    series : list[Ts6Series]
        TS6 series that the rows name.
    """
    rows: dict[int, list] = {}
    ts_series: list[Ts6Series] = []
    nper = int(time.ends.size)
    for keyword in SFR_FORCINGS:
        values = getattr(net, keyword)
        if values is None:
            continue
        values = np.atleast_2d(np.asarray(values, dtype=float))
        scale = forcing_targets(keyword, net)
        targets = np.flatnonzero(scale > 0.0)
        if targets.size == 0:
            continue
        # A forcing constant in time on every target reach is one row per reach in period 0.
        if values.shape[0] <= 1 or bool(np.all(values[:, targets] == values[0, targets])):
            for reach in targets.tolist():
                rows.setdefault(0, []).append([int(reach), keyword, float(values[0, reach])])
            continue
        if use_ts6(nper, mode, ts6_min_periods):
            uniform = bool(np.all(scale[targets] == 1.0))
            tag = _TS6_KEYWORD_TAGS.get(keyword, keyword[:4])
            if uniform:
                name = f"sfr_{tag}"[:MAX_TS6_NAME_LEN]
                for reach in targets.tolist():
                    rows.setdefault(0, []).append([int(reach), keyword, name])
                times, vals = times_and_values(time, values[:nper, targets[0]])
                ts_series.append(Ts6Series(name=name, times=times, values=vals))
            else:
                for reach in targets.tolist():
                    name = f"sfr_{tag}_{int(reach)}"[:MAX_TS6_NAME_LEN]
                    rows.setdefault(0, []).append([int(reach), keyword, name])
                    times, vals = times_and_values(time, values[:nper, reach])
                    ts_series.append(Ts6Series(name=name, times=times, values=vals))
            continue
        for reach in targets.tolist():
            changed_rows(rows, reach, keyword, values[:, reach], nper)
    return rows, ts_series


def sfr_diversion_rows(net) -> tuple[list[list], dict[int, int], dict[int, list]]:
    """The DIVERSIONS rows, the number of diversions of each reach and the PERIOD rows.

    MF6 numbers the diversions of one reach from 0 (idv) and keeps a flow until a later
    period changes it.

    Parameters
    ----------
    net : ReachNetwork
        River network with its diversions, from `model.streams.resolve_network`.

    Returns
    -------
    declared : list[list]
        DIVERSIONS rows (source reach, idv, target reach, rule).
    count : dict[int, int]
        Number of diversions of each source reach.
    rows : dict[int, list]
        PERIOD rows of the diverted flows by period number.
    """
    if net.diversion_source is None:
        return [], {}, {}
    declared: list[list] = []
    count: dict[int, int] = {}
    rows: dict[int, list] = {}
    columns = zip(
        net.diversion_source.tolist(),
        net.diversion_target.tolist(),
        net.diversion_rule.tolist(),
        net.diversion_flow.T.tolist(),
        strict=True,
    )
    for source, target, rule, flow in columns:
        idv = count.get(source, 0)
        count[source] = idv + 1
        declared.append([source, idv, target, rule])
        for kper, value in enumerate(flow):
            if kper == 0 or value != flow[kper - 1]:
                rows.setdefault(kper, []).append([source, "diversion", idv, value])
    return declared, count, rows


# --- the water the channels hold at the start ---------------------------------------------------


def stores_water(model: Model) -> bool:
    """Whether the reaches keep water from one step to the next. A steady run stores nothing.

    Parameters
    ----------
    model : Model
        Model of the run.

    Returns
    -------
    bool
        True when a network has storage and a period is transient.
    """
    return any(net.storage for net in model.rivers) and not np.all(model.time.steady)


def put_reach_stages(sfr, net, stages: dict[str, float]) -> None:
    """Set the stage of each reach before the first transient step of a built SFR package.

    Without them MODFLOW 6 starts from empty channels, after a steady first period too, and
    the outflow drops until they are full again.

    Parameters
    ----------
    sfr : flopy.mf6.ModflowGwfsfr
        Built SFR package, from `solvers.modflow6.streams.write_streams`.
    net : ReachNetwork
        River network of the package, from `model.streams.resolve_network`.
    stages : dict[str, float]
        Stage of each reach in m, by reach id, from `solvers.modflow6.initial_state.reach_start`. A
        stage under the bed is raised to the bed.
    """
    beds = zip(net.ids, net.rtp, strict=True)
    # MODFLOW 6 stops on a stage under the bed
    rows = [[ifno, max(stages[reach], float(bed))] for ifno, (reach, bed) in enumerate(beds)]
    sfr.initialstages.set_data(rows)


# --- the observations ---------------------------------------------------------------------------


def _sfr_obs(net, *, has_mover: bool):
    """Build the SFR OBS6 records and the entry that names each one.

    The records are the scalars of each reach, its exchange with the groundwater when it has a cell
    and its mover flows.

    Parameters
    ----------
    net : ReachNetwork
        River network, from `model.streams.resolve_network`.
    has_mover : bool
        True when a transfer goes from or to a reach. Set in
        `solvers.modflow6.streams.write_streams`.

    Returns
    -------
    tuple
        Records (name, type, (reach,)) and one entry per record with its name, network, reach and
        quantity.
    """
    obslist: list[tuple] = []
    entries: list[dict] = []
    for ifno in range(net.n):
        head = {"network_id": str(net.name), "reach": ifno}
        for obstype, quantity in SFR_SCALAR_OBSTYPES:
            name = f"r{ifno}_{quantity}"
            obslist.append((name, obstype, (ifno,)))
            entries.append({"obsname": name, **head, "quantity": quantity})
        if int(net.layer[ifno]) >= 0:
            name = f"r{ifno}_gw_exchange"
            obslist.append((name, "sfr", (ifno,)))
            entries.append({"obsname": name, **head, "quantity": "gw_exchange"})
        if has_mover:
            for obstype, quantity in (("to-mvr", "to_mvr"), ("from-mvr", "from_mvr")):
                name = f"r{ifno}_{quantity}"
                obslist.append((name, obstype, (ifno,)))
                entries.append({"obsname": name, **head, "quantity": quantity})
    return obslist, entries
