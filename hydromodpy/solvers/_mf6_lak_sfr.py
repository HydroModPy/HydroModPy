"""The LAK, SFR and MVR packages of a MODFLOW 6 GWF model, written as the v2 writes them.

`add_packages` is called from `mf6.build` after the plain GWF packages: it adds the LAK
package (one per `Model.lakes`, with its `laktab` table and its OBS6 file), the SFR
package (one per `Model.rivers`, with its OBS6 file) and the MVR package built from
`Model.transfers`. Every number is already in the `Model`; this module only shapes the
records, names the files and sets the flags (`pname`, `mover`, `maxmvr`, `maxpackages`).
The solver options arbitrate the inline versus TS6 lake and stream forcings
(`ProcessSpecific.lak_forcing_mode` / `ts6_min_periods`), and a prior or solved start
carries its lake stages into the LAK `strt` (`apply_lake_stages` rewrites them on a
built package, as the v2 does between spin-up cycles).

v2: solver/modflow6/builders/lake.py, _lake_outlets.py, lake_outflow.py, lake_obs.py,
mvr.py, sfr.py, _sfr_period.py, support/time_series.py, and the package calls of
build.py (LAK before SFR, MVR last).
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
from hydromodpy.model.streams import forcing_targets
from hydromodpy.time import TimeAxis, lengths

LAK_STAGE_SUFFIX = ".lak.stage"
"""The end of the binary file MODFLOW 6 writes the stage of each lake in, at every time step."""

DEFAULT_SURFDEP = 0.1
"""Small depression depth that smooths the dry/wet behaviour of a lake, m."""

MAX_TS6_NAME_LEN = 16
"""HMP keeps TS6 series names within the MF6 16-char identifier convention."""

MAX_LAKE_TAG_LEN = 24
"""Keeps the longest composed LAK obs name within MF6's 40-char LENOBSNAME."""

KIND_PACKAGE = {"lake": "LAK", "reach": "SFR", "drain": "DRN"}
"""The MVR package name of each transfer kind."""

LAKE_FORCINGS = ("rainfall", "evaporation", "runoff", "inflow", "withdrawal")
"""The LAK period keywords, rates first (m/s), then volumetric (m3/s), v2 order."""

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
"""The SFR period keywords in the v2 emission order."""

_TS6_KEYWORD_TAGS = {"inflow": "in", "runoff": "ro", "rainfall": "rain", "evaporation": "evap"}


def safe_lake_tag(lake_id: str) -> str:
    """A filename-safe, length-bounded tag of one lake id, for LAK files and obs names."""
    safe = "".join(ch if ch.isalnum() else "_" for ch in str(lake_id))
    if len(safe) <= MAX_LAKE_TAG_LEN:
        return safe
    digest = hashlib.blake2b(str(lake_id).encode("utf-8"), digest_size=3).hexdigest()
    return f"{safe[: MAX_LAKE_TAG_LEN - 7]}_{digest}"


def band_runoff(
    surface: np.ndarray, stage: float, cells: np.ndarray, areas: np.ndarray, recharge: float
) -> float:
    """Runoff rate [m3/s] the emerged band of one lake sheds to the pool at one step.

    `surface` is the surface elevation of every cell (the bed of a band cell of an
    emerged lake, which the caller reads as the head of the top layer there): a band
    cell is emerged when its surface stands at or above the lake `stage` (v2
    `exposed_band_area`). `cells` and `areas` are the band cells and their plan
    areas, `recharge` the recharge rate of the step [m/s]. The emerged area sheds
    `recharge * area` to the pool. Pure, called at each step by the libmf6 runner.
    """
    cells = np.asarray(cells, dtype=np.int64)
    band_cells = np.asarray(surface, dtype=float)[cells]
    band = np.asarray(areas, dtype=float)[cells][band_cells >= float(stage)]
    return float(recharge) * float(band.sum())


@dataclass(frozen=True)
class Ts6Series:
    """One named external TS6 series: `times` are simulation-relative, strictly increasing."""

    name: str
    times: tuple[float, ...]
    values: tuple[float, ...]
    interpolation: str = "stepwise"
    sfac: float | None = None


def _validate_ts6_names(series: Sequence[Ts6Series]) -> None:
    names = [s.name for s in series]
    if len(set(names)) != len(names):
        raise SolverError(f"TS6 series names must be unique; got {names}.", code="E405")
    for name in names:
        if not name:
            raise SolverError("TS6 series name must be non-empty.", code="E405")
        if len(name) > MAX_TS6_NAME_LEN:
            raise SolverError(
                f"TS6 series name '{name}' exceeds the {MAX_TS6_NAME_LEN}-char TS6 name "
                "convention.",
                code="E405",
            )


def _validate_ts6_times(times: tuple[float, ...]) -> None:
    if not times:
        raise SolverError("TS6 series must declare at least one time.", code="E405")
    for earlier, later in zip(times, times[1:], strict=False):
        if later <= earlier:
            raise SolverError(
                f"TS6 times must be strictly increasing; got {earlier} then {later}.",
                code="E405",
            )


def build_ts6_table(series: Sequence[Ts6Series]) -> tuple[list, list, list]:
    """Pack series that share one time axis into FloPy TS6 records (v2 build_ts6_table)."""
    if not series:
        raise SolverError("build_ts6_table requires at least one series.", code="E405")
    _validate_ts6_names(series)
    reference = series[0].times
    _validate_ts6_times(reference)
    for s in series:
        if s.times != reference:
            raise SolverError(
                "All TS6 series in one file must share the same time axis; "
                f"'{s.name}' differs from '{series[0].name}'.",
                code="E405",
            )
        if len(s.values) != len(reference):
            raise SolverError(
                f"TS6 series '{s.name}' has {len(s.values)} values for {len(reference)} times.",
                code="E405",
            )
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
            f"{type(package).__name__} has no '.ts' child package; it does not "
            "support TS6 time series.",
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
    """Whether a non-constant forcing goes to an external TS6 file (v2 resolve_use_ts6)."""
    if nper <= 1:
        return False
    if mode == "inline":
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


def _emit_forcing_rows(
    rows: dict[int, list],
    ts_series: list[Ts6Series],
    *,
    number: int,
    keyword: str,
    values: np.ndarray,
    time: TimeAxis,
    series_name: str,
    mode: str,
    ts6_min_periods: int,
) -> None:
    """One LAK period row per stress period where the value changes, or a TS6 name."""
    values = np.asarray(values, dtype=float).ravel()
    nper = int(time.ends.size)
    if values.size <= 1 or bool(np.all(values == values[0])):
        rows.setdefault(0, []).append([int(number), keyword, float(values[0])])
        return
    if _use_ts6(nper, mode, ts6_min_periods):
        rows.setdefault(0, []).append([int(number), keyword, series_name])
        times, vals = _ts6_times_and_values(time, values[:nper])
        ts_series.append(Ts6Series(name=series_name, times=times, values=vals))
        return
    previous = None
    for kper in range(min(values.size, nper)):
        value = float(values[kper])
        if previous is None or value != previous:
            rows.setdefault(kper, []).append([int(number), keyword, value])
            previous = value


def _lak_period_rows(
    model: Model, lakes: Sequence, outlets: Sequence, *, mode: str, ts6_min_periods: int
) -> tuple[dict[int, list], list[Ts6Series]]:
    """The LAK PERIOD rows and TS6 series: status holds, lake forcings, outlet rates."""
    time = model.time
    steady = np.asarray(time.steady, dtype=bool)
    rows: dict[int, list] = {}
    ts_series: list[Ts6Series] = []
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
            _emit_forcing_rows(
                rows,
                ts_series,
                number=index,
                keyword=keyword,
                values=values,
                time=time,
                series_name=f"lak{index}_{keyword}"[:MAX_TS6_NAME_LEN],
                mode=mode,
                ts6_min_periods=ts6_min_periods,
            )
    for outlet in outlets:
        if str(outlet.kind).upper() != "SPECIFIED":
            continue
        if outlet.rate is not None:
            rows.setdefault(0, []).append([int(outlet.index), "rate", float(outlet.rate)])
        elif outlet.forcing is not None:
            raise SolverError(
                f"flow.sinks_sources.lakes outlet {int(outlet.index)} is SPECIFIED with a "
                "transient forcing, which is not built in this version; give it a constant "
                "rate.",
                code="E405",
            )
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
            previous = None
            for kper in range(min(values.shape[0], nper)):
                value = float(values[kper, reach])
                if previous is None or value != previous:
                    rows.setdefault(kper, []).append([int(reach), keyword, value])
                    previous = value
    return rows, ts_series


def _lak_obs_spec(lakes: Sequence, outlets: Sequence, *, has_mover: bool, obs_file: str):
    """The LAK OBS6 continuous spec: per-lake scalars, per-connection and per-outlet rows."""
    obslist: list[tuple] = []
    for index, lake in enumerate(lakes):
        tag = safe_lake_tag(lake.id)
        for obstype, quantity in LAKE_SCALAR_OBSTYPES:
            obslist.append((f"{tag}_{quantity}", obstype, (index,)))
        if has_mover:
            obslist.append((f"{tag}_from_mvr", "from-mvr", (index,)))
        for iconn in range(int(lake.conn_layer.size)):
            obslist.append((f"{tag}_lak_{iconn}", "lak", (index,), (iconn,)))
    for outlet in outlets:
        tag = safe_lake_tag(lakes[outlet.lake].id)
        number = int(outlet.index)
        obslist.append((f"{tag}_outlet_{number}", "outlet", (number,)))
        obslist.append((f"{tag}_ext_outflow_{number}", "ext-outflow", (number,)))
        if has_mover:
            obslist.append((f"{tag}_to_mvr_{number}", "to-mvr", (number,)))
    return {(obs_file, "binary"): obslist}


def _sfr_obs_spec(net, *, has_mover: bool, obs_file: str):
    """The SFR OBS6 continuous spec: per-reach scalars, gw exchange, mover series."""
    obslist: list[tuple] = []
    for ifno in range(net.n):
        for obstype, quantity in SFR_SCALAR_OBSTYPES:
            obslist.append((f"r{ifno}_{quantity}", obstype, (ifno,)))
        if int(net.layer[ifno]) >= 0:
            obslist.append((f"r{ifno}_gw_exchange", "sfr", (ifno,)))
        if has_mover:
            obslist.append((f"r{ifno}_to_mvr", "to-mvr", (ifno,)))
            obslist.append((f"r{ifno}_from_mvr", "from-mvr", (ifno,)))
    return {(obs_file, "binary"): obslist}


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


def _cutoff_wall_faces(model: Model, lake) -> list[list[int]]:
    """The faces of one lake's cutoff wall, lake side first (v2 lake_obs.py
    cutoff_wall_flow_faces): the faces of the wall line, which the barrier named after the
    lake bars in wall order, then the shore faces the line seals, the lake-shore faces
    whose outside cell carries no LAK connection. The Model keeps no wall line, so the
    list order is the wall order of the line faces, then the shore faces, not the v2
    station order along the line."""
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


def lak_meta(
    model: Model, name: str, lakes: Sequence, outlets: Sequence, *, has_mover: bool
) -> dict:
    """The `{name}.lak.meta.json` payload the reader re-keys the LAK obs file with (v2
    builders/lake_obs.py build_lake_obs_spec): one entry per obs name, and the cutoff-wall
    faces read with the GWF budget."""
    entries: list[dict] = []
    for lake in lakes:
        tag = safe_lake_tag(lake.id)
        for _obstype, quantity in LAKE_SCALAR_OBSTYPES:
            entries.append(
                {"obsname": f"{tag}_{quantity}", "lake_id": str(lake.id), "quantity": quantity}
            )
        if has_mover:
            entries.append(
                {"obsname": f"{tag}_from_mvr", "lake_id": str(lake.id), "quantity": "from_mvr"}
            )
        for iconn in range(int(lake.conn_layer.size)):
            entries.append(
                {
                    "obsname": f"{tag}_lak_{iconn}",
                    "lake_id": str(lake.id),
                    "quantity": "lak_connection",
                    "iconn": iconn,
                    "under_dam": str(lake.conn_kind[iconn]).strip().upper() == "VERTICAL",
                }
            )
    for outlet in outlets:
        lake_id = str(lakes[int(outlet.lake)].id)
        tag = safe_lake_tag(lake_id)
        number = int(outlet.index)
        entries.append(
            {"obsname": f"{tag}_outlet_{number}", "lake_id": lake_id, "quantity": "outlet"}
        )
        entries.append(
            {
                "obsname": f"{tag}_ext_outflow_{number}",
                "lake_id": lake_id,
                "quantity": "ext_outflow",
            }
        )
        if has_mover:
            entries.append(
                {"obsname": f"{tag}_to_mvr_{number}", "lake_id": lake_id, "quantity": "to_mvr"}
            )
    walls = {}
    for lake in lakes:
        faces = _cutoff_wall_faces(model, lake)
        if faces:
            walls[str(lake.id)] = faces
    return {
        "obs_file": f"{name}.lak.obs.bin",
        "budgetcsv": f"{name}.lak.budget.csv",
        "budget_bin": f"{name}.lak.cbc",
        "entries": entries,
        "cutoff_walls": walls,
        "gwf_budget_bin": f"{name}.cbc",
    }


def sfr_meta(net, name: str, *, has_mover: bool) -> dict:
    """The `{name}.sfr.meta.json` payload: one entry per obs name, and the reach geometry
    the `sfr_reaches` table reads (v2 builders/_sfr_period.py build_sfr_obs_spec + the
    reach_geometry of builders/sfr.py)."""
    entries: list[dict] = []
    for ifno in range(net.n):
        for _obstype, quantity in SFR_SCALAR_OBSTYPES:
            entries.append(
                {
                    "obsname": f"r{ifno}_{quantity}",
                    "network_id": str(net.name),
                    "reach": ifno,
                    "quantity": quantity,
                }
            )
        if int(net.layer[ifno]) >= 0:
            entries.append(
                {
                    "obsname": f"r{ifno}_gw_exchange",
                    "network_id": str(net.name),
                    "reach": ifno,
                    "quantity": "gw_exchange",
                }
            )
        if has_mover:
            entries.append(
                {
                    "obsname": f"r{ifno}_to_mvr",
                    "network_id": str(net.name),
                    "reach": ifno,
                    "quantity": "to_mvr",
                }
            )
            entries.append(
                {
                    "obsname": f"r{ifno}_from_mvr",
                    "network_id": str(net.name),
                    "reach": ifno,
                    "quantity": "from_mvr",
                }
            )
    reaches = [
        {
            "ifno": ifno,
            "layer": int(net.layer[ifno]) if int(net.layer[ifno]) >= 0 else None,
            "cell2d": int(net.cell[ifno]) if int(net.layer[ifno]) >= 0 else None,
            "rlen": float(net.rlen[ifno]),
            "rwid": float(net.rwid[ifno]),
            "rgrd": float(net.rgrd[ifno]),
            "rtp": float(net.rtp[ifno]),
            "rbth": float(net.rbth[ifno]),
            "rhk": float(net.rhk[ifno]),
            "manning": float(net.man[ifno]),
            "strahler": int(net.strahler[ifno]),
            "ustrf": float(net.ustrf[ifno]),
            "downstream": [int(d) for d in net.downstream_of(ifno)],
        }
        for ifno in range(net.n)
    ]
    return {
        "obs_file": f"{name}.sfr.obs.bin",
        "network_id": str(net.name),
        "reach_count": int(net.n),
        "entries": entries,
        "reaches": reaches,
    }


def _start_stages(model: Model) -> dict[str, float]:
    """The lake stages a prior or solved state carries, by lake id (v2 build_lak_package_args)."""
    initial = getattr(model, "initial", None)
    if isinstance(initial, PriorState | SolvedState):
        return dict(initial.lake_stages or {})
    return {}


def apply_lake_stages(lak, stages: dict[str, float]) -> None:
    """Set the starting stage of each lake in a built LAK package, all digits kept.

    `stages` maps a lake id to its stage in metres; a lake absent from it keeps its
    stage. The package names its lakes by boundname, which is the lake id.
    """
    import numpy as np

    current = lak.packagedata.get_data()
    names = list(current.dtype.names)
    kinds = [(name, "O" if name == "strt" else current.dtype[name]) for name in names]
    rows = [list(row) for row in current]
    strt, boundname = names.index("strt"), names.index("boundname")
    for row in rows:
        lake_id = str(row[boundname])
        if lake_id in stages:
            row[strt] = repr(float(stages[lake_id]))
    lak.packagedata.set_data(np.rec.fromrecords([tuple(row) for row in rows], dtype=kinds))


def _add_lak(
    gwf, model: Model, name: str, transfers: Sequence, *, mode: str, ts6_min_periods: int
) -> dict:
    """The LAK package, its laktab tables, its OBS6 file and its TS6 files."""
    import flopy

    lakes = list(model.lakes)
    outlets = [outlet for lake in lakes for outlet in lake.outlets]
    has_mover = any(t.from_kind == "lake" or t.to_kind == "lake" for t in transfers)
    surfdep = max(
        (float(lake.surfdep) for lake in lakes if lake.surfdep is not None),
        default=DEFAULT_SURFDEP,
    )
    stages = _start_stages(model)
    packagedata = [
        [
            index,
            float(stages.get(lake.id, lake.start_stage)),
            int(lake.conn_layer.size),
            str(lake.id),
        ]
        for index, lake in enumerate(lakes)
    ]
    connectiondata = [
        [
            index,
            iconn,
            (int(lake.conn_layer[iconn]), int(lake.conn_cell[iconn])),
            str(lake.conn_kind[iconn]),
            float(lake.conn_bedleak[iconn]),
            float(lake.conn_belev[iconn]),
            float(lake.conn_telev[iconn]),
            float(lake.conn_len[iconn]),
            float(lake.conn_width[iconn]),
        ]
        for index, lake in enumerate(lakes)
        for iconn in range(int(lake.conn_layer.size))
    ]
    tables = []
    laktab_specs = []
    for index, lake in enumerate(lakes):
        filename = f"{name}.{safe_lake_tag(lake.id)}.laktab"
        tables.append([index, filename])
        laktab_specs.append(
            {
                "table": [
                    (float(s), float(v), float(a))
                    for s, v, a in zip(
                        lake.table_stage, lake.table_volume, lake.table_sarea, strict=True
                    )
                ],
                "filename": filename,
            }
        )
    outlet_rows = [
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
    perioddata, ts_series = _lak_period_rows(
        model, lakes, outlets, mode=mode, ts6_min_periods=ts6_min_periods
    )
    args = {
        "nlakes": len(lakes),
        "noutlets": len(outlet_rows),
        "ntables": len(tables),
        "packagedata": packagedata,
        "connectiondata": connectiondata,
        "tables": tables,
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
    lak = flopy.mf6.ModflowGwflak(gwf, pname="LAK", **args)
    if ts_series:
        attach_time_series(lak, ts_series, filename=f"{name}.lak.ts")
    for spec in laktab_specs:
        flopy.mf6.ModflowUtllaktab(
            gwf,
            nrow=len(spec["table"]),
            ncol=3,
            table=spec["table"],
            filename=spec["filename"],
            parent_file=lak,
        )
    obs_file = f"{name}.lak.obs.bin"
    lak.obs.initialize(
        filename=f"{name}.lak.obs",
        digits=10,
        print_input=False,
        continuous=_lak_obs_spec(lakes, outlets, has_mover=has_mover, obs_file=obs_file),
    )
    return {
        "laktab": {lake.id: f"{name}.{safe_lake_tag(lake.id)}.laktab" for lake in lakes},
        "obs": f"{name}.lak.obs",
        "meta": lak_meta(model, name, lakes, outlets, has_mover=has_mover),
    }


def _add_sfr(
    gwf, model: Model, name: str, transfers: Sequence, *, mode: str, ts6_min_periods: int
) -> dict | None:
    """The SFR package, its OBS6 file and its TS6 files, or None without a network."""
    import flopy

    rivers = list(model.rivers)
    if not rivers:
        return None
    net = rivers[0]
    has_mover = any(t.from_kind == "reach" or t.to_kind == "reach" for t in transfers)
    route_drainage = any(t.from_kind == "drain" for t in transfers)
    packagedata = []
    connectiondata = []
    for ifno in range(net.n):
        layer, cell = int(net.layer[ifno]), int(net.cell[ifno])
        cellid = (layer, cell) if layer >= 0 else (-1, -1)
        upstream = net.up_val[net.up_ptr[ifno] : net.up_ptr[ifno + 1]]
        downstream = net.down_val[net.down_ptr[ifno] : net.down_ptr[ifno + 1]]
        packagedata.append(
            [
                ifno,
                cellid,
                float(net.rlen[ifno]),
                float(net.rwid[ifno]),
                float(net.rgrd[ifno]),
                float(net.rtp[ifno]),
                float(net.rbth[ifno]),
                float(net.rhk[ifno]),
                float(net.man[ifno]),
                int(upstream.size + downstream.size),
                float(net.ustrf[ifno]),
                0,
            ]
        )
        connectiondata.append([ifno, *(int(u) for u in upstream), *(-int(d) for d in downstream)])
    perioddata, ts_series = sfr_period_rows(
        net, model.time, mode=mode, ts6_min_periods=ts6_min_periods
    )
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
    if net.downstream_increasing and not route_drainage:
        args["maximum_picard_iterations"] = 1
    if perioddata:
        args["perioddata"] = perioddata
    if has_mover:
        args["mover"] = True
    sfr = flopy.mf6.ModflowGwfsfr(gwf, pname="SFR", **args)
    if ts_series:
        attach_time_series(sfr, ts_series, filename=f"{name}.sfr.ts")
    obs_file = f"{name}.sfr.obs.bin"
    sfr.obs.initialize(
        filename=f"{name}.sfr.obs",
        digits=10,
        print_input=False,
        continuous=_sfr_obs_spec(net, has_mover=has_mover, obs_file=obs_file),
    )
    return {"obs": f"{name}.sfr.obs", "meta": sfr_meta(net, name, has_mover=has_mover)}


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


def add_packages(gwf, model: Model, name: str, options) -> dict:
    """Add LAK (with its laktab tables and observations), SFR (with observations) and MVR to a
    flopy GWF model, as the v2 writes them. `options` is the solver Options, whose
    [solver.modflow6.process_specific] section arbitrates inline versus TS6 forcings.
    Return what the run and the reader need later:
    {"lakes": [lake ids in LAK order], "reaches": n, "obs": {kind: file name},
    "meta": {sidecar file name: payload}, ...}; `mf6.write_sidecars` writes the meta
    payloads beside the solver files."""
    if len(model.rivers) > 1:
        raise SolverError(
            "flow.sinks_sources.sfr declares several networks; one SFR network per "
            "model is supported (merge the networks or split the model).",
            code="E405",
        )
    ps = options.process_specific
    mode = str(ps.lak_forcing_mode)
    ts6_min_periods = int(ps.ts6_min_periods)
    transfers = list(model.transfers)
    rows = _mvr_rows(transfers)
    out: dict = {"lakes": [lake.id for lake in model.lakes], "reaches": 0, "obs": {}, "meta": {}}
    if model.lakes:
        lak = _add_lak(gwf, model, name, transfers, mode=mode, ts6_min_periods=ts6_min_periods)
        out["obs"]["lak"] = lak["obs"]
        out["laktab"] = lak["laktab"]
        out["meta"][f"{name}.lak.meta.json"] = lak["meta"]
    sfr = _add_sfr(gwf, model, name, transfers, mode=mode, ts6_min_periods=ts6_min_periods)
    if sfr is not None:
        out["reaches"] = int(model.rivers[0].n)
        out["obs"]["sfr"] = sfr["obs"]
        out["meta"][f"{name}.sfr.meta.json"] = sfr["meta"]
    if rows:
        _add_mvr(gwf, rows)
        out["mvr"] = len(rows)
        out["mover_packages"] = sorted({row[0] for row in rows} | {row[2] for row in rows})
    return out
