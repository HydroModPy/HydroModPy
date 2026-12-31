"""LAK: the lakes of the `Model`, written for MODFLOW 6.

At each time step LAK solves the water balance of each lake,

    dV/dt = rainfall + runoff + inflow + gwf_in - evaporation - withdrawal - gwf_out - outflow,

with V(stage) the curve of its table (laktab), m3. A connection to a cell of the aquifer carries
q = C (head - stage), m3/s, where C (m2/s) is the bed of the lake in series with the aquifer,

    C = 1 / (1 / (bedleak A) + 1 / C_aq)

A VERTICAL connection crosses half a cell, C_aq = K33 A / (half the cell thickness). A HORIZONTAL
one crosses the length connlen, C_aq = K connwidth * wet thickness / connlen.

`write_lakes` writes the package with its tables, its observations and the series of its forcings.
The water a lake sends to a reach, or receives from one, is a transfer (MVR), written in
`packages.py`. Units are SI, as in the Model.
Reference: the MODFLOW 6 input-output guide, package GWF-LAK.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence

import numpy as np

from hydromodpy.grid import geometry
from hydromodpy.model import Model
from hydromodpy.model.initial import PriorState, SolvedState
from hydromodpy.model.lakes import gate_key, release_key
from hydromodpy.solvers.modflow6.time_series import (
    MAX_TS6_NAME_LEN,
    Ts6Series,
    attach_time_series,
    changed_rows,
    times_and_values,
    use_ts6,
)
from hydromodpy.time import TimeAxis

LAK_STAGE_SUFFIX = ".lak.stage"
"""Suffix of the binary file MODFLOW 6 writes the stage of each lake into, per step."""

MAX_LAKE_TAG_LEN = 24
"""Longest lake tag, so the composed LAK obs names stay within MF6's 40-char LENOBSNAME."""

LAKE_FORCINGS = ("rainfall", "evaporation", "runoff", "inflow", "withdrawal")
"""The LAK period keywords: surface rates first (m/s), then volumetric (m3/s)."""

SET_AT_EACH_STEP = ("GATE", "BACKFLOW")
"""The outlets whose discharge `libmf6_process.steps` writes, a SPECIFIED one for MODFLOW 6."""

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


def write_lakes(gwf, model: Model, name: str, options) -> dict | None:
    """The LAK package, its laktab tables, its OBS6 file and its TS6 file, None without a lake.

    Returns what the reader of the run needs to name the observations and the connections.

    Parameters
    ----------
    gwf : flopy.mf6.ModflowGwf
        Flow model the package is added to. Set in `solvers.modflow6.packages.assemble`.
    model : Model
        Model of the run, with its lakes.
    name : str
        Name of the flow model in the file names.
    options : Options
        Options of the solver, from `[solver]`.

    Returns
    -------
    dict | None
        Names of the observations, the connections that cross the bed and the cutoff walls, None
        without a lake.
    """
    import flopy

    if not model.lakes:
        return None
    lakes = list(model.lakes)
    outlets = [outlet for lake in lakes for outlet in lake.outlets]
    has_mover = any(t.from_kind == "lake" or t.to_kind == "lake" for t in model.transfers)
    # SURFDEP is one value for the whole package, so the deepest asked depression wins.
    surfdep = max(
        (float(lake.surfdep) for lake in lakes if lake.surfdep is not None),
        default=options.surface_water.surface_depression,
    )
    tables = {f"{name}.{safe_lake_tag(lake.id)}.laktab": _lak_table(lake) for lake in lakes}
    outlet_rows = _lak_outlet_rows(outlets)
    perioddata, ts_series = _lak_period_rows(
        model,
        lakes,
        outlets,
        mode=options.forcing_mode,
        ts6_min_periods=options.ts6_min_periods,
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
    numbers = options.surface_water
    if numbers.lake_iterations is not None:
        args["maximum_iterations"] = numbers.lake_iterations
    if numbers.lake_stage_change is not None:
        args["maximum_stage_change"] = numbers.lake_stage_change
    if options.lak_implicit:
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


# %% the lakes, their connections, tables and outlets


def safe_lake_tag(lake_id: str) -> str:
    """A filename-safe, length-bounded tag of one lake id, for LAK files and obs names.

    Parameters
    ----------
    lake_id : str
        Id of a lake. Set in `solvers.modflow6.lakes._lak_obs` or
        `solvers.modflow6.lakes.write_lakes`.

    Returns
    -------
    str
        Id with only letters, digits and `_`, cut and hashed when longer than `MAX_LAKE_TAG_LEN`.
    """
    safe = "".join(ch if ch.isalnum() else "_" for ch in str(lake_id))
    if len(safe) <= MAX_LAKE_TAG_LEN:
        return safe
    digest = hashlib.blake2b(str(lake_id).encode("utf-8"), digest_size=3).hexdigest()
    return f"{safe[: MAX_LAKE_TAG_LEN - 7]}_{digest}"


def _lak_packagedata(lakes: Sequence, stages: dict[str, float]) -> list[list]:
    """PACKAGEDATA: `[ifno, strt, nlakeconn, boundname]`, the starting stage in m.

    Parameters
    ----------
    lakes : Sequence
        Lakes of the Model. From `Model.lakes`.
    stages : dict[str, float]
        Starting stage by lake id, in m, a lake absent from it takes its own. From
        `solvers.modflow6.lakes._start_stages`.

    Returns
    -------
    list[list]
        One row `[ifno, strt, nlakeconn, boundname]` per lake.
    """
    return [
        [i, float(stages.get(lake.id, lake.start_stage)), int(lake.conn_layer.size), str(lake.id)]
        for i, lake in enumerate(lakes)
    ]


def _lak_connectiondata(lakes: Sequence) -> list[list]:
    """Build the CONNECTIONDATA rows of the lakes.

    A row is `[ifno, iconn, cellid, claktype, bedleak, belev, telev, connlen, connwidth]`, bedleak
    in 1/s and lengths in m.

    Parameters
    ----------
    lakes : Sequence
        Lakes of the Model. From `Model.lakes`.

    Returns
    -------
    list[list]
        One row per connection of each lake.
    """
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
    """The laktab rows of one lake: stage [m], volume [m3], surface area [m2].

    Parameters
    ----------
    lake : Lake
        Lake of the Model. Set in `solvers.modflow6.lakes.write_lakes`.

    Returns
    -------
    list[tuple[float, float, float]]
        Rows of stage in m, volume in m3 and surface area in m2.
    """
    columns = zip(lake.table_stage, lake.table_volume, lake.table_sarea, strict=True)
    return [(float(stage), float(volume), float(area)) for stage, volume, area in columns]


def _lak_outlet_rows(outlets: Sequence) -> list[list]:
    """OUTLETS: `[outletno, lakein, lakeout, couttype, invert, width, rough, slope]`.

    Parameters
    ----------
    outlets : Sequence
        Outlets of all the lakes. Set in `solvers.modflow6.lakes.write_lakes`.

    Returns
    -------
    list[list]
        One row `[outletno, lakein, lakeout, couttype, invert, width, rough, slope]` per outlet.
    """
    return [
        [
            int(o.index),
            int(o.lake),
            int(o.receiver),
            "SPECIFIED" if o.kind in SET_AT_EACH_STEP else str(o.kind).strip().upper(),
            float(o.invert),
            float(o.width),
            float(o.rough),
            float(o.slope),
        ]
        for o in outlets
    ]


def _cutoff_wall_faces(model: Model, lake) -> list[list[int]]:
    """List the faces of the cutoff wall of one lake, lake side first.

    They are the faces of the wall line, which the barrier named after the lake bars, then the shore
    faces the line seals, the lake-shore faces whose outside cell carries no LAK connection. The
    Model keeps no wall line, so the list order is the wall order of the line faces, then the shore
    faces.

    Parameters
    ----------
    model : Model
        Model of the run.
    lake : Lake
        Lake of the Model. Set in `solvers.modflow6.lakes.write_lakes`.

    Returns
    -------
    list[list[int]]
        Faces as pairs of cells, none for a lake without a wall.
    """
    lake_cells = {int(c) for c in lake.cells}
    faces: list[list[int]] = []
    seen: set[tuple[int, int]] = set()

    def add(a: int, b: int) -> None:
        """Append one face once, its lake cell first.

        Parameters
        ----------
        a : int
            First cell of the face. Set in `solvers.modflow6.lakes._cutoff_wall_faces`.
        b : int
            Second cell of the face. Set in `solvers.modflow6.lakes._cutoff_wall_faces`.
        """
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
    if wall is None:
        return []  # a dry shore face of a lake without a wall is no wall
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


# %% the forcings of each period


def _lak_period_rows(
    model: Model, lakes: Sequence, outlets: Sequence, *, mode: str, ts6_min_periods: int
) -> tuple[dict[int, list], list[Ts6Series]]:
    """The LAK PERIOD rows and TS6 series: status holds, lake forcings, outlet releases.

    Parameters
    ----------
    model : Model
        Model of the run.
    lakes : Sequence
        Lakes of the Model. From `Model.lakes`.
    outlets : Sequence
        Outlets of all the lakes. Set in `solvers.modflow6.lakes.write_lakes`.
    mode : str
        Way a moving series is written, from `[solver]` `forcing_mode`.
    ts6_min_periods : int
        Setting `ts6_min_periods` of `[solver]`, which with `mode` picks TS6 series or period rows.

    Returns
    -------
    rows : dict[int, list]
        PERIOD rows by stress period.
    ts_series : list[Ts6Series]
        TS6 series of the forcings.
    """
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
        if outlet.kind in SET_AT_EACH_STEP:  # a TS6 series would overwrite it
            rows.setdefault(0, []).append([int(outlet.index), "rate", 0.0])
        if outlet.kind != "SPECIFIED":
            continue
        number = int(outlet.index)
        values = lakes[outlet.lake].forcings[release_key(number)]
        _series_rows(rows, ts_series, time, number, "rate", f"lak_out{number}_rate", values, **how)
    return rows, ts_series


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

    Parameters
    ----------
    rows : dict[int, list]
        PERIOD rows by stress period, filled in place.
    ts_series : list[Ts6Series]
        TS6 series, filled in place.
    time : TimeAxis
        Time axis of the Model.
    number : int
        Number of the lake or of the outlet.
    keyword : str
        LAK period keyword.
    name : str
        Name of the TS6 series, cut to `MAX_TS6_NAME_LEN`.
    series : np.ndarray
        Values per stress period, or one constant.
    mode : str
        Way a moving series is written, from `[solver]` `forcing_mode`.
    ts6_min_periods : int
        Setting `ts6_min_periods` of `[solver]`, which with `mode` picks TS6 series or period rows.
    """
    nper = int(time.ends.size)
    values = np.asarray(series, dtype=float).ravel()
    name = name[:MAX_TS6_NAME_LEN]
    if values.size <= 1 or bool(np.all(values == values[0])):
        rows.setdefault(0, []).append([number, keyword, float(values[0])])
    elif use_ts6(nper, mode, ts6_min_periods):
        rows.setdefault(0, []).append([number, keyword, name])
        times, vals = times_and_values(time, values[:nper])
        ts_series.append(Ts6Series(name=name, times=times, values=vals))
    else:
        changed_rows(rows, number, keyword, values, nper)


def lake_bands(model: Model) -> list[dict]:
    """The lakes with exposed-band runoff, as `libmf6_process.steps` reads them.

    Parameters
    ----------
    model : Model
        Model of the run.

    Returns
    -------
    list[dict]
        One entry per lake with exposed-band runoff: its number, bed elevations, areas, runoff rate
        and base runoff.
    """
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


def lake_rules(model: Model) -> dict:
    """What `libmf6_process.steps` sets in the lakes at each step, from the stage before it.

    Parameters
    ----------
    model : Model
        Model of the run.

    Returns
    -------
    dict
        Empty when nothing follows the stage. Else `bands`, from `lake_bands`; `gates`, the law,
        the outlet and the series per period of each gate, its target as a volume in m3; `sills`,
        the outlet, the crest, the width and the two lakes of each way over a drowned weir; `tables`,
        the stages and volumes of the lakes these read; `steady`, one flag per period.
    """

    def table_of(index: int) -> list[list[float]]:
        """Return the stages and the volumes of the table of a lake.

        Parameters
        ----------
        index : int
            Number of the lake, from 0.

        Returns
        -------
        list[list[float]]
            Stages in m, then volumes in m3.
        """
        lake = model.lakes[index]
        return [lake.table_stage.tolist(), lake.table_volume.tolist()]

    gates, sills = [], []
    tables: dict[str, list[list[float]]] = {}
    for index, lake in enumerate(model.lakes):
        for outlet in lake.outlets:
            number = int(outlet.index)
            if outlet.drowned_by is not None:
                other = int(outlet.drowned_by)
                tables |= {str(index): table_of(index), str(other): table_of(other)}
                sills.append(
                    {
                        "outlet": number,
                        "back": outlet.kind == "BACKFLOW",
                        "lake": index,
                        "other": other,
                        "crest": float(outlet.invert),
                        "width": float(outlet.width),
                    }
                )
            if outlet.gate is None:
                continue
            tables[str(index)] = table_of(index)
            series = {
                name: lake.forcings.get(gate_key(number, name))
                for name in ("opening", "target", "minimum")
            }
            if series["target"] is not None:
                series["target"] = np.interp(series["target"], lake.table_stage, lake.table_volume)
            gate = outlet.gate
            gates.append(
                {
                    "outlet": number,
                    "lake": index,
                    "coefficient": gate.coefficient,
                    "origin": gate.origin,
                    "exponent": gate.exponent,
                    "stage": gate.stage.tolist(),
                    "discharge": gate.discharge.tolist(),
                    "response": gate.response,
                    **{k: None if v is None else v.tolist() for k, v in series.items()},
                }
            )
    bands = lake_bands(model)
    if not (bands or gates or sills):
        return {}
    steady = np.asarray(model.time.steady, dtype=bool).tolist()
    return {"bands": bands, "gates": gates, "sills": sills, "tables": tables, "steady": steady}


# %% the stage a run starts from


def _start_stages(model: Model) -> dict[str, float]:
    """The lake stages a prior or solved state carries, by lake id.

    Parameters
    ----------
    model : Model
        Model of the run.

    Returns
    -------
    dict[str, float]
        Stage by lake id of a prior or solved state, in m, else empty.
    """
    initial = model.initial
    if isinstance(initial, PriorState | SolvedState):
        return dict(initial.lake_stages or {})
    return {}


def apply_lake_stages(lak, stages: dict[str, float]) -> None:
    """Set the starting stage of each lake of a built LAK package.

    `stages` maps a lake id to its stage in metres; a lake absent from it keeps its stage.
    The package names its lakes by boundname, which is the lake id.

    Parameters
    ----------
    lak : flopy.mf6.ModflowGwflak
        Built LAK package. Set in `solvers.modflow6.initial_state.set_start_state`.
    stages : dict[str, float]
        Starting stage by lake id, in m, a lake absent from it keeps its stage. Set in
        `solvers.modflow6.initial_state.set_start_state`.
    """
    packagedata = lak.packagedata.get_data()
    for row in packagedata:
        lake_id = str(row["boundname"])
        if lake_id in stages:
            row["strt"] = float(stages[lake_id])
    lak.packagedata.set_data(packagedata)


# %% the observations


def _lak_obs(lakes: Sequence, outlets: Sequence, *, has_mover: bool):
    """Build the LAK OBS6 records and the entry that names each one.

    They are per-lake scalars and per-outlet rows.

    Parameters
    ----------
    lakes : Sequence
        Lakes of the Model. From `Model.lakes`.
    outlets : Sequence
        Outlets of all the lakes. Set in `solvers.modflow6.lakes.write_lakes`.
    has_mover : bool
        True when a transfer starts or ends at a lake, which adds the mover observations. Set in
        `solvers.modflow6.lakes.write_lakes`.

    Returns
    -------
    tuple
        Observation records, and their entries with `obsname`, `lake_id` and `quantity`.
    """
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
        if outlet.kind == "GATE":
            name = f"{tag}_gate_{number}"
            obslist.append((name, "outlet", (number,)))
            entries.append({"obsname": name, "lake_id": lake_id, "quantity": "gate"})
        if has_mover:
            name = f"{tag}_to_mvr_{number}"
            obslist.append((name, "to-mvr", (number,)))
            entries.append({"obsname": name, "lake_id": lake_id, "quantity": "to_mvr"})
    return obslist, entries
