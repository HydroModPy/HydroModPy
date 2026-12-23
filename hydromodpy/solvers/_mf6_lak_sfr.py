"""The LAK, SFR and MVR packages of a MODFLOW 6 GWF model, written from the `Model`.

`add_packages` adds the LAK package (one per `Model.lakes`, with its laktab table and its
OBS6 file), the SFR package (one per `Model.rivers`, with its OBS6 file) and the MVR
package built from `Model.transfers`, together with the TS6 files of the transient
forcings. Every number is already in SI in the `Model`; this module shapes the records and
names the files. The solver options arbitrate inline versus TS6 forcings, and a prior or
solved start carries its lake stages into the LAK `strt`.

Per lake and time step LAK solves the water balance
dV/dt = rainfall + runoff + inflow + gwf_in - evaporation - withdrawal - gwf_out - outflow,
with V(stage) the laktab curve. The GWF exchange of a connection is q = C (head - stage),
where the conductance C is the lake bed in series with the aquifer,
C = 1 / (1 / (bedleak A) + 1 / C_aq). A VERTICAL connection crosses half a cell,
C_aq = K33 A / (half the cell thickness). A HORIZONTAL one crosses the length connlen,
C_aq = K connwidth * wet thickness / connlen. SFR routes the outflow of each reach downstream with the
Manning-Strickler law; MVR moves a rule-based share of an available flow. Reference: the
MODFLOW 6 input-output guide, packages GWF-LAK, GWF-SFR, GWF-MVR, TS6 and OBS6.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from hydromodpy.errors import SolverError
from hydromodpy.grid import geometry
from hydromodpy.model import Model
from hydromodpy.model.initial import PriorState, SolvedState
from hydromodpy.model.lakes import release_key
from hydromodpy.model.streams import forcing_targets
from hydromodpy.time import TimeAxis, lengths

LAK_STAGE_SUFFIX = ".lak.stage"
"""Suffix of the binary file MODFLOW 6 writes the stage of each lake into, per step."""

DEFAULT_SURFDEP = 0.1
"""Default lake depression depth smoothing the wet/dry transition, m."""

MAX_TS6_NAME_LEN = 16
"""TS6 series names stay within the MF6 16-character identifier convention."""

MAX_LAKE_TAG_LEN = 24
"""Longest lake tag, so the composed LAK obs names stay within MF6's 40-char LENOBSNAME."""

KIND_PACKAGE = {"lake": "LAK", "reach": "SFR", "drain": "DRN"}
"""The MVR package name of each transfer kind."""

LAKE_FORCINGS = ("rainfall", "evaporation", "runoff", "inflow", "withdrawal")
"""The LAK period keywords: surface rates first (m/s), then volumetric (m3/s)."""

LAKE_SCALAR_OBSTYPES = (
    ("stage", "stage"),
    ("volume", "volume"),
    ("surface-area", "surface_area"),
    ("ext-inflow", "inflow"),
    ("outlet-inflow", "outlet_inflow"),
    ("rainfall", "rainfall"),
    ("evaporation", "evaporation"),
    ("runoff", "runoff"),
    ("withdrawal", "withdrawal"),
    ("storage", "lake_storage"),
)
"""The per-lake scalar LAK observation types, mapped to their series name."""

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


def safe_lake_tag(lake_id: str) -> str:
    """A filename-safe, length-bounded tag of one lake id, for LAK files and obs names."""
    safe = "".join(ch if ch.isalnum() else "_" for ch in str(lake_id))
    if len(safe) <= MAX_LAKE_TAG_LEN:
        return safe
    digest = hashlib.blake2b(str(lake_id).encode("utf-8"), digest_size=3).hexdigest()
    return f"{safe[: MAX_LAKE_TAG_LEN - 7]}_{digest}"


def lake_bands(model: Model) -> list[dict]:
    """The lakes with exposed-band runoff, as `_mf6_library.steps` reads them."""
    bands = []
    for index, lake in enumerate(model.lakes):
        if lake.band_runoff_rate is None:
            continue
        bed = model.lake_bed[lake.id]
        cells = sorted(bed.bed_by_cell)
        base = lake.forcings.get("runoff", np.zeros(lake.band_runoff_rate.size))
        bands.append(
            {
                "lake": index,
                "bed": [float(bed.bed_by_cell[c]) for c in cells],
                "area": [float(bed.area_by_cell[c]) for c in cells],
                "rate": lake.band_runoff_rate.tolist(),
                "base": base.tolist(),
            }
        )
    return bands


# --- TS6 time series -------------------------------------------------------------


@dataclass(frozen=True)
class Ts6Series:
    """One named external TS6 series: `times` are simulation-relative, strictly increasing."""

    name: str
    times: tuple[float, ...]
    values: tuple[float, ...]
    interpolation: str = "stepwise"
    sfac: float | None = None


def _refuse_ts6(message: str) -> None:
    raise SolverError(f"TS6 {message}", code="E405")


def build_ts6_table(series: Sequence[Ts6Series]) -> tuple[list, list, list]:
    """Pack series that share one time axis into FloPy TS6 records.

    Returns the `timeseries` rows (one per time, the time then one column per series),
    the name record and the interpolation-method record.
    """
    if not series:
        _refuse_ts6("needs at least one series.")
    reference = series[0].times
    if not reference:
        _refuse_ts6("series must declare at least one time.")
    for earlier, later in zip(reference, reference[1:], strict=False):
        if later <= earlier:
            _refuse_ts6(f"times must be strictly increasing; got {earlier} then {later}.")
    names = [s.name for s in series]
    if len(set(names)) != len(names):
        _refuse_ts6(f"series names must be unique; got {names}.")
    for s in series:
        if not s.name:
            _refuse_ts6("series name must be non-empty.")
        if len(s.name) > MAX_TS6_NAME_LEN:
            _refuse_ts6(f"series name '{s.name}' exceeds the {MAX_TS6_NAME_LEN}-char convention.")
        if s.times != reference:
            _refuse_ts6(
                f"all series in one file must share one time axis; "
                f"'{s.name}' differs from '{series[0].name}'."
            )
        if len(s.values) != len(reference):
            _refuse_ts6(f"series '{s.name}' has {len(s.values)} values for {len(reference)} times.")
    timeseries = [
        [float(reference[i]), *(float(s.values[i]) for s in series)] for i in range(len(reference))
    ]
    return timeseries, [s.name for s in series], [str(s.interpolation) for s in series]


def attach_time_series(package, series: Sequence[Ts6Series], *, filename: str) -> None:
    """Attach one TS6 file of named series to a built package through its `.ts` child."""
    timeseries, namerecord, methodrecord = build_ts6_table(series)
    ts = getattr(package, "ts", None)
    if ts is None:
        raise SolverError(
            f"{type(package).__name__} has no '.ts' child package; it does not support TS6 "
            "time series.",
            code="E405",
        )
    sfacrecord = (
        None
        if all(s.sfac is None for s in series)
        else [[float(s.sfac) if s.sfac is not None else 1.0] for s in series]
    )
    ts.initialize(
        time_series_namerecord=namerecord,
        interpolation_methodrecord=methodrecord,
        sfacrecord=sfacrecord,
        timeseries=timeseries,
        filename=filename,
    )


def _use_ts6(nper: int, mode: str, ts6_min_periods: int) -> bool:
    """Whether a non-constant forcing goes to an external TS6 file."""
    if nper <= 1 or mode == "inline":
        return False
    if mode == "ts6":
        return True
    return nper > ts6_min_periods


def _ts6_times_and_values(time: TimeAxis, values: np.ndarray) -> tuple[tuple, tuple]:
    """The TS6 axis covering the whole simulation, one breakpoint per period start."""
    perlen = lengths(time)
    cumulative = np.cumsum(perlen)
    starts = np.concatenate(([0.0], cumulative[:-1]))
    times = tuple(float(t) for t in starts) + (float(cumulative[-1]),)
    vals = tuple(float(v) for v in values) + (float(values[-1]),)
    return times, vals


# --- LAK and SFR stress-period rows ------------------------------------------------


def _changed_rows(
    rows: dict[int, list], number: int, keyword: str, values: np.ndarray, nper: int
) -> None:
    """One row in each period where the value differs from the previous period."""
    previous = None
    for kper in range(min(values.size, nper)):
        value = float(values[kper])
        if previous is None or value != previous:
            rows.setdefault(kper, []).append([int(number), keyword, value])
            previous = value


def _series_rows(
    rows: dict[int, list],
    ts_series: list[Ts6Series],
    time: TimeAxis,
    number: int,
    keyword: str,
    name: str,
    series: np.ndarray,
    *,
    mode: str,
    ts6_min_periods: int,
) -> None:
    """One PERIOD setting of a lake or an outlet from its values per period.

    A constant is a single row in period 0. A series that moves is a TS6 series `name` set in
    period 0, or one row in each period where the value changes.
    """
    nper = int(time.ends.size)
    values = np.asarray(series, dtype=float).ravel()
    name = name[:MAX_TS6_NAME_LEN]
    if values.size <= 1 or bool(np.all(values == values[0])):
        rows.setdefault(0, []).append([number, keyword, float(values[0])])
    elif _use_ts6(nper, mode, ts6_min_periods):
        rows.setdefault(0, []).append([number, keyword, name])
        times, vals = _ts6_times_and_values(time, values[:nper])
        ts_series.append(Ts6Series(name=name, times=times, values=vals))
    else:
        _changed_rows(rows, number, keyword, values, nper)


def _lak_period_rows(
    model: Model, lakes: Sequence, outlets: Sequence, *, mode: str, ts6_min_periods: int
) -> tuple[dict[int, list], list[Ts6Series]]:
    """The LAK PERIOD rows and TS6 series: status holds, lake forcings, outlet releases."""
    time = model.time
    steady = np.asarray(time.steady, dtype=bool)
    rows: dict[int, list] = {}
    ts_series: list[Ts6Series] = []
    how = {"mode": mode, "ts6_min_periods": ts6_min_periods}
    for index, lake in enumerate(lakes):
        if lake.steady_hold and steady.size and bool(steady[0]):
            rows.setdefault(0, []).append([index, "status", "CONSTANT"])
            first_transient = next((k for k, flag in enumerate(steady) if not flag), None)
            if first_transient is not None:
                rows.setdefault(first_transient, []).append([index, "status", "ACTIVE"])
        for keyword in LAKE_FORCINGS:
            values = lake.forcings.get(keyword)
            if values is None:
                continue
            if keyword == "runoff" and lake.band_runoff_rate is not None:
                continue  # set at each step (`lake_bands`); a TS6 series would overwrite it
            name = f"lak{index}_{keyword}"
            _series_rows(rows, ts_series, time, index, keyword, name, values, **how)
    for outlet in outlets:
        if outlet.kind != "SPECIFIED":
            continue
        number = int(outlet.index)
        values = lakes[outlet.lake].forcings[release_key(number)]
        _series_rows(rows, ts_series, time, number, "rate", f"lak_out{number}_rate", values, **how)
    return rows, ts_series


def sfr_period_rows(
    net, time: TimeAxis, *, mode: str, ts6_min_periods: int
) -> tuple[dict[int, list], list[Ts6Series]]:
    """The SFR PERIOD rows and TS6 series, per forcing keyword and per target reach."""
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
        if _use_ts6(nper, mode, ts6_min_periods):
            uniform = bool(np.all(scale[targets] == 1.0))
            tag = _TS6_KEYWORD_TAGS.get(keyword, keyword[:4])
            if uniform:
                name = f"sfr_{tag}"[:MAX_TS6_NAME_LEN]
                for reach in targets.tolist():
                    rows.setdefault(0, []).append([int(reach), keyword, name])
                times, vals = _ts6_times_and_values(time, values[:nper, targets[0]])
                ts_series.append(Ts6Series(name=name, times=times, values=vals))
            else:
                for reach in targets.tolist():
                    name = f"sfr_{tag}_{int(reach)}"[:MAX_TS6_NAME_LEN]
                    rows.setdefault(0, []).append([int(reach), keyword, name])
                    times, vals = _ts6_times_and_values(time, values[:nper, reach])
                    ts_series.append(Ts6Series(name=name, times=times, values=vals))
            continue
        for reach in targets.tolist():
            _changed_rows(rows, reach, keyword, values[:, reach], nper)
    return rows, ts_series


def sfr_diversion_rows(net) -> tuple[list[list], dict[int, int], dict[int, list]]:
    """The DIVERSIONS rows, the number of diversions of each reach and the PERIOD rows.

    MF6 numbers the diversions of one reach from 0 (idv) and keeps a flow until a later
    period changes it.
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


# --- the packages -----------------------------------------------------------------


def _lak_packagedata(lakes: Sequence, stages: dict[str, float]) -> list[list]:
    """PACKAGEDATA: `[ifno, strt, nlakeconn, boundname]`, the starting stage in m."""
    return [
        [i, float(stages.get(lake.id, lake.start_stage)), int(lake.conn_layer.size), str(lake.id)]
        for i, lake in enumerate(lakes)
    ]


def _lak_connectiondata(lakes: Sequence) -> list[list]:
    """CONNECTIONDATA: `[ifno, iconn, cellid, claktype, bedleak, belev, telev, connlen,
    connwidth]`, bedleak in 1/s and lengths in m."""
    rows = []
    for i, lake in enumerate(lakes):
        conns = zip(
            lake.conn_layer,
            lake.conn_cell,
            lake.conn_kind,
            lake.conn_bedleak,
            lake.conn_belev,
            lake.conn_telev,
            lake.conn_len,
            lake.conn_width,
            strict=True,
        )
        for iconn, (layer, cell, kind, leak, belev, telev, clen, cwid) in enumerate(conns):
            cellid = (int(layer), int(cell))
            values = (float(leak), float(belev), float(telev), float(clen), float(cwid))
            rows.append([i, iconn, cellid, str(kind), *values])
    return rows


def _lak_table(lake) -> list[tuple[float, float, float]]:
    """The laktab rows of one lake: stage [m], volume [m3], surface area [m2]."""
    columns = zip(lake.table_stage, lake.table_volume, lake.table_sarea, strict=True)
    return [(float(stage), float(volume), float(area)) for stage, volume, area in columns]


def _lak_outlet_rows(outlets: Sequence) -> list[list]:
    """OUTLETS: `[outletno, lakein, lakeout, couttype, invert, width, rough, slope]`."""
    return [
        [
            int(o.index),
            int(o.lake),
            int(o.receiver),
            str(o.kind).strip().upper(),
            float(o.invert),
            float(o.width),
            float(o.rough),
            float(o.slope),
        ]
        for o in outlets
    ]


def _add_lak(
    gwf,
    model: Model,
    name: str,
    transfers: Sequence,
    *,
    mode: str,
    ts6_min_periods: int,
    implicit: bool,
) -> dict:
    """The LAK package, its laktab tables, its OBS6 file and its TS6 file.

    Returns what the reader of the run needs to name the observations and the connections.
    """
    import flopy

    lakes = list(model.lakes)
    outlets = [outlet for lake in lakes for outlet in lake.outlets]
    has_mover = any(t.from_kind == "lake" or t.to_kind == "lake" for t in transfers)
    # SURFDEP is one value for the whole package, so the deepest asked depression wins.
    surfdep = max(
        (float(lake.surfdep) for lake in lakes if lake.surfdep is not None),
        default=DEFAULT_SURFDEP,
    )
    tables = {f"{name}.{safe_lake_tag(lake.id)}.laktab": _lak_table(lake) for lake in lakes}
    outlet_rows = _lak_outlet_rows(outlets)
    perioddata, ts_series = _lak_period_rows(
        model, lakes, outlets, mode=mode, ts6_min_periods=ts6_min_periods
    )
    args = {
        "nlakes": len(lakes),
        "noutlets": len(outlet_rows),
        "ntables": len(tables),
        "packagedata": _lak_packagedata(lakes, _start_stages(model)),
        "connectiondata": _lak_connectiondata(lakes),
        "tables": [[index, filename] for index, filename in enumerate(tables)],
        "boundnames": True,
        "surfdep": surfdep,
        "time_conversion": 1.0,
        "length_conversion": 1.0,
        "print_stage": True,
        "print_flows": True,
        "save_flows": True,
        "stage_filerecord": f"{name}{LAK_STAGE_SUFFIX}",
        "budget_filerecord": f"{name}.lak.cbc",
        "budgetcsv_filerecord": f"{name}.lak.budget.csv",
    }
    if outlet_rows:
        args["outlets"] = outlet_rows
    if perioddata:
        args["perioddata"] = perioddata
    if has_mover:
        args["mover"] = True
    if implicit:
        args["implicit"] = True
    lak = flopy.mf6.ModflowGwflak(gwf, pname="LAK", **args)
    if ts_series:
        attach_time_series(lak, ts_series, filename=f"{name}.lak.ts")
    for filename, table in tables.items():
        flopy.mf6.ModflowUtllaktab(
            gwf, nrow=len(table), ncol=3, table=table, filename=filename, parent_file=lak
        )
    obs_file = f"{name}.lak.obs.bin"
    obslist, entries = _lak_obs(lakes, outlets, has_mover=has_mover)
    lak.obs.initialize(
        filename=f"{name}.lak.obs",
        digits=10,
        print_input=False,
        continuous={(obs_file, "binary"): obslist},
    )
    walls = {str(lake.id): faces for lake in lakes if (faces := _cutoff_wall_faces(model, lake))}
    # one flag per connection, in the order of the package: does it cross the bed of the lake
    beds = {
        str(lake.id): [str(kind).strip().upper() == "VERTICAL" for kind in lake.conn_kind]
        for lake in lakes
    }
    return {"obs_file": obs_file, "entries": entries, "connections": beds, "cutoff_walls": walls}


def _add_sfr(
    gwf, model: Model, name: str, transfers: Sequence, *, mode: str, ts6_min_periods: int
) -> dict | None:
    """The SFR package, its OBS6 file and its TS6 file, None without a network.

    Returns what the reader of the run needs: the observations and the reach geometry.
    """
    import flopy

    rivers = list(model.rivers)
    if not rivers:
        return None
    net = rivers[0]
    has_mover = any(t.from_kind == "reach" or t.to_kind == "reach" for t in transfers)
    route_drainage = any(t.from_kind == "drain" for t in transfers)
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
        net, model.time, mode=mode, ts6_min_periods=ts6_min_periods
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
    if net.downstream_increasing and not route_drainage:
        args["maximum_picard_iterations"] = 1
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


def _mvr_rows(transfers: Sequence) -> list[list]:
    """The MVR period-0 rows `[pname1, id1, pname2, id2, mvrtype, value]`, 0-based ids."""
    return [
        [
            KIND_PACKAGE[t.from_kind],
            int(t.from_id),
            KIND_PACKAGE[t.to_kind],
            int(t.to_id),
            str(t.rule).strip().upper(),
            float(t.value),
        ]
        for t in transfers
    ]


def _add_mvr(gwf, rows: Sequence) -> None:
    """The MVR package, built last: it names packages that must already exist."""
    import flopy

    packages = sorted({(str(row[0]),) for row in rows} | {(str(row[2]),) for row in rows})
    flopy.mf6.ModflowGwfmvr(
        gwf,
        pname="MVR",
        maxmvr=len(rows),
        maxpackages=len(packages),
        packages=packages,
        perioddata={0: list(rows)},
    )


# --- observations ----------------------------------------------------------------


def _lak_obs(lakes: Sequence, outlets: Sequence, *, has_mover: bool):
    """The LAK OBS6 records and the entry that names each one: per-lake scalars and
    per-outlet rows."""
    obslist: list[tuple] = []
    entries: list[dict] = []
    for index, lake in enumerate(lakes):
        tag = safe_lake_tag(lake.id)
        lake_id = str(lake.id)
        for obstype, quantity in LAKE_SCALAR_OBSTYPES:
            name = f"{tag}_{quantity}"
            obslist.append((name, obstype, (index,)))
            entries.append({"obsname": name, "lake_id": lake_id, "quantity": quantity})
        if has_mover:
            name = f"{tag}_from_mvr"
            obslist.append((name, "from-mvr", (index,)))
            entries.append({"obsname": name, "lake_id": lake_id, "quantity": "from_mvr"})
    for outlet in outlets:
        lake_id = str(lakes[int(outlet.lake)].id)
        tag = safe_lake_tag(lake_id)
        number = int(outlet.index)
        for obstype, quantity in (("outlet", "outlet"), ("ext-outflow", "ext_outflow")):
            name = f"{tag}_{quantity}_{number}"
            obslist.append((name, obstype, (number,)))
            entries.append({"obsname": name, "lake_id": lake_id, "quantity": quantity})
        if has_mover:
            name = f"{tag}_to_mvr_{number}"
            obslist.append((name, "to-mvr", (number,)))
            entries.append({"obsname": name, "lake_id": lake_id, "quantity": "to_mvr"})
    return obslist, entries


def _sfr_obs(net, *, has_mover: bool):
    """The SFR OBS6 records and the entry that names each one: per-reach scalars, gw exchange,
    mover."""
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


def _cutoff_wall_faces(model: Model, lake) -> list[list[int]]:
    """The faces of one lake's cutoff wall, lake side first: the faces of the wall line,
    which the barrier named after the lake bars, then the shore faces the line seals, the
    lake-shore faces whose outside cell carries no LAK connection. The Model keeps no
    wall line, so the list order is the wall order of the line faces, then the shore faces.
    """
    lake_cells = {int(c) for c in lake.cells}
    faces: list[list[int]] = []
    seen: set[tuple[int, int]] = set()

    def add(a: int, b: int) -> None:
        key = (min(a, b), max(a, b))
        if key in seen:
            return
        seen.add(key)
        a_in, b_in = a in lake_cells, b in lake_cells
        if a_in and not b_in:
            faces.append([a, b])
        elif b_in and not a_in:
            faces.append([b, a])
        else:
            faces.append([a, b])

    wall = next((b for b in model.barriers if b.name == lake.id), None)
    if wall is not None:
        for a, b in zip(wall.cell_a, wall.cell_b, strict=True):
            add(int(a), int(b))
    if lake_cells:
        geo = geometry(model.grid)
        lake_mask = np.zeros(geo.n_cells, dtype=bool)
        lake_mask[sorted(lake_cells)] = True
        connected = {int(c) for c in lake.conn_cell}
        edge_cells = geo.edge_cells
        for a, b in edge_cells[edge_cells[:, 1] >= 0].tolist():
            if lake_mask[a] != lake_mask[b]:
                outside = b if lake_mask[a] else a
                if outside not in connected:
                    add(int(a), int(b))
    return faces


# --- start stages ------------------------------------------------------------------


def _start_stages(model: Model) -> dict[str, float]:
    """The lake stages a prior or solved state carries, by lake id."""
    initial = model.initial
    if isinstance(initial, PriorState | SolvedState):
        return dict(initial.lake_stages or {})
    return {}


def apply_lake_stages(lak, stages: dict[str, float]) -> None:
    """Set the starting stage of each lake of a built LAK package.

    `stages` maps a lake id to its stage in metres; a lake absent from it keeps its stage.
    The package names its lakes by boundname, which is the lake id.
    """
    packagedata = lak.packagedata.get_data()
    for row in packagedata:
        lake_id = str(row["boundname"])
        if lake_id in stages:
            row["strt"] = float(stages[lake_id])
    lak.packagedata.set_data(packagedata)


def stores_water(model: Model) -> bool:
    """Whether the reaches keep water from one step to the next. A steady run stores nothing."""
    return any(net.storage for net in model.rivers) and not np.all(model.time.steady)


def put_reach_stages(sfr, net, stages: dict[str, float]) -> None:
    """Set the stage of each reach before the first transient step of a built SFR package.

    Without them MODFLOW 6 starts from empty channels, after a steady first period too, and
    the outflow drops until they are full again.
    """
    beds = zip(net.ids, net.rtp, strict=True)
    # MODFLOW 6 stops on a stage under the bed
    rows = [[ifno, max(stages[reach], float(bed))] for ifno, (reach, bed) in enumerate(beds)]
    sfr.initialstages.set_data(rows)


# --- the entry point -----------------------------------------------------------------


def add_packages(gwf, model: Model, name: str, options) -> dict:
    """Add LAK, SFR and MVR to a flopy GWF model.

    Returns `{"meta": {"<name>.<lak|sfr>.meta.json": record}}`, one record per LAK and SFR
    package, under the key the reader of the run asks for to name the observations. The flat
    keys `lak_forcing_mode` and `ts6_min_periods` of [solver] arbitrate inline versus TS6.
    """
    if len(model.rivers) > 1:
        raise SolverError(
            "sfr declares several networks; one SFR network per model is supported "
            "(merge the networks or split the model).",
            code="E405",
        )
    mode = str(options.lak_forcing_mode)
    ts6_min_periods = int(options.ts6_min_periods)
    transfers = list(model.transfers)
    meta = {}
    if model.lakes:
        meta[f"{name}.lak.meta.json"] = _add_lak(
            gwf,
            model,
            name,
            transfers,
            mode=mode,
            ts6_min_periods=ts6_min_periods,
            implicit=options.lak_implicit,
        )
    sfr = _add_sfr(gwf, model, name, transfers, mode=mode, ts6_min_periods=ts6_min_periods)
    if sfr is not None:
        meta[f"{name}.sfr.meta.json"] = sfr
    if transfers:
        _add_mvr(gwf, _mvr_rows(transfers))
    return {"meta": meta}
