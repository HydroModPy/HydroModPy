"""Read every output of a MODFLOW 6 flow run into the store, from `sim.folder` (files by
`sim.native["name"]`); fluxes keep the MODFLOW sign."""

from __future__ import annotations

import csv
import json
import math
from pathlib import Path

import numpy as np

from hydromodpy.errors import SolverError
from hydromodpy.model.column import top_active_layer as column_top_active
from hydromodpy.solvers import Sim
from hydromodpy.time import ends_epoch_s


def _pairs(text: str) -> dict[str, str]:
    return {k.replace("~", " "): v for k, v in (p.split(":", 1) for p in text.split())}


SCALAR_RECORDS = frozenset(
    "FLOW-JA-FACE FLOW RIGHT FACE FLOW FRONT FACE FLOW LOWER FACE DATA-SPDIS DATA-SAT".split()
)

COMPONENTS = _pairs(
    "RCHA:recharge RCH:recharge RECHARGE:recharge DRN:drain DRAINS:drain DRAIN:drain "
    "DRAINS~(DRT):drain DRN-TO-MVR:drain_to_mover LAK-TO-MVR:lake_to_mover "
    "SFR-TO-MVR:stream_to_mover WEL:well WELLS:well RIV:river RIVER~LEAKAGE:river "
    "STREAM~LEAKAGE:stream LAKE~SEEPAGE:lake CHD:constant_head CONSTANT~HEAD:constant_head "
    "EVT:evapotranspiration EVTA:evapotranspiration ET:evapotranspiration GHB:general_head "
    "HEAD~DEP~BOUNDS:general_head STORAGE:storage STO-SS:storage_ss STO-SY:storage_sy "
    "LAK:lake SFR:stream MVR:mover"
)
"""Budget record text of MODFLOW -> budget term name of FIELDS."""

TIME_UNIT_SECONDS = {
    k: float(v)
    for k, v in _pairs("SECONDS:1 MINUTES:60 HOURS:3600 DAYS:86400 YEARS:31536000").items()
}

LAKE_RATES = frozenset(
    "gwf_exchange lake_bed_vertical_exchange rainfall evaporation runoff inflow withdrawal "
    "ext_outflow lake_storage outlet outlet_inflow to_mvr from_mvr lak_connection".split()
)
LAKE_NEGATED = frozenset("ext_outflow outlet to_mvr".split())
LAKE_UNITS = _pairs("stage:m volume:m3 surface_area:m2")
SFR_RATES = frozenset(
    "downstream_flow ext_inflow ext_outflow gw_exchange to_mvr from_mvr runoff".split()
)
SFR_NEGATED = frozenset("downstream_flow ext_outflow to_mvr gw_exchange".split())
SFR_UNITS = _pairs("stage:m depth:m")
OBS_NO_DATA = 1.0e29  # above this an obs value is the MF6 no-data sentinel, read as zero flow


def component(text: str) -> str:
    key = " ".join(str(text).upper().split())
    return COMPONENTS.get(key, key.lower())


def heads(hds: Path, nlay: int, n: int) -> tuple[np.ndarray, np.ndarray, list]:
    import flopy

    f = flopy.utils.HeadFile(str(hds))
    times = np.asarray(f.get_times(), dtype=float)
    stamps = f.get_kstpkper()
    data = np.stack([np.asarray(f.get_data(totim=t), float).reshape(nlay, n) for t in times])
    return data, times, stamps


def per_cell(rec, nlay: int, n: int) -> np.ndarray:
    if isinstance(rec, np.ndarray) and rec.dtype.names:
        out = np.zeros((nlay, n), dtype=np.float64)
        idx = np.asarray(rec["node"], dtype=np.int64) - 1
        np.add.at(out, (idx // n, idx % n), np.asarray(rec["q"], dtype=np.float64))
        return out
    return np.asarray(rec, dtype=np.float64).reshape(nlay, n)


def _cbc_index(cbc: Path):
    import flopy

    f = flopy.utils.CellBudgetFile(str(cbc), precision="double")
    kk = [tuple(int(v) for v in k) for k in f.get_kstpkper()]
    delt = np.diff(np.concatenate(([0.0], np.asarray(f.get_times(), dtype=float))))
    return f, kk, delt


def _groups(steps, stamps) -> list[list[int]]:
    out, start = [], 0
    for stamp in stamps:
        stop = steps.index(tuple(int(v) for v in stamp)) + 1
        out.append(list(range(start, stop)))
        start = stop
    return out


def _wsum(values: list[float], weights: list[float]) -> float:
    total = float(weights[0]) * float(values[0])
    for w, v in zip(weights[1:], values[1:], strict=True):
        total += float(w) * float(v)
    return total


def budget(
    cbc: Path, stamps: list, nlay: int, n: int, catchment=None
) -> tuple[dict[str, np.ndarray], list[str], list[tuple]]:
    """Per-cell budget terms (time, nlay, n) per saved head, and the budget rows (v2 sum order)."""
    f, kk, delt = _cbc_index(cbc)
    names = []
    for raw in f.get_unique_record_names():
        text = raw.decode().strip() if isinstance(raw, bytes) else str(raw).strip()
        if " ".join(text.upper().split()) not in SCALAR_RECORDS:
            names.append(text)
    order = [component(t) for t in names]
    groups = _groups(kk, stamps)
    out: dict[str, np.ndarray] = {}
    rows: list[tuple] = []
    for text, term in zip(names, order, strict=True):
        stack = np.zeros((len(groups), nlay, n))
        for g, steps in enumerate(groups):
            weights = delt[steps] / delt[steps].sum()
            used, ins, outs, basin = [], [], [], ([], []) if catchment is not None else None
            for w, step in zip(weights, steps, strict=True):
                recs = f.get_data(kstpkper=kk[step], text=text)
                if not recs:
                    continue
                grid = per_cell(recs[0], nlay, n)
                stack[g] += w * grid
                used.append(float(w))
                ins.append(float(np.maximum(grid, 0.0).sum()))
                outs.append(float(np.minimum(grid, 0.0).sum()))
                if basin is not None:
                    part = grid[:, catchment]
                    basin[0].append(float(np.maximum(part, 0.0).sum()))
                    basin[1].append(float(np.minimum(part, 0.0).sum()))
            if not used:
                continue
            rows.append((g, "domain", term, _wsum(ins, used), abs(_wsum(outs, used))))
            if basin is not None:
                rows.append(
                    (g, "catchment", term, _wsum(basin[0], used), abs(_wsum(basin[1], used)))
                )
        out[term] = stack
    return out, order, rows


def wells_pumped_percent(cbc: Path, model, n: int) -> float | None:
    wells = model.wells
    if not wells:
        return None
    f, kk, delt = _cbc_index(cbc)
    requested: dict[tuple[int, int], float] = {}
    applied: dict[tuple[int, int], float] = {}
    for (kstp, kper), dt in zip(kk, delt, strict=True):
        for w in wells:
            key = (int(w.layer), int(w.cell))
            requested[key] = requested.get(key, 0.0) + float(w.rate[int(kper)]) * float(dt)
        for rec in f.get_data(kstpkper=(int(kstp), int(kper)), text="WEL"):
            for item in np.atleast_1d(rec):
                node = int(item["node"]) - 1
                key = (node // n, node % n)
                applied[key] = applied.get(key, 0.0) + float(item["q"]) * float(dt)
    wanted = sum(abs(v) for v in requested.values())
    if wanted <= 0.0:
        return None
    return 100.0 * sum(abs(applied.get(cell, 0.0)) for cell in requested) / wanted


def _bdict(t: int, zone: str, comp: str, value: float) -> dict:
    return {
        "timestep": t,
        "zone_id": zone,
        "component": comp,
        "unit": "m3 s-1",
        "flux_in": max(value, 0.0),
        "flux_out": abs(min(value, 0.0)),
    }


def listing_balance(lst: Path, stamps: list, spt: float = 1.0):
    """The water balance of the listing, one row per saved period, in m3/s."""
    import flopy
    import pandas as pd

    from hydromodpy.budget import percent_error

    inc, _ = flopy.utils.Mf6ListBudget(str(lst)).get_budget()
    keys = [(int(r["time_step"]), int(r["stress_period"])) for r in inc]
    names = inc.dtype.names

    def mean(key, steps, w):
        if key not in names:
            return 0.0
        values = [float(inc[i][key]) for i in steps]
        return values[0] if len(values) == 1 else float(np.dot(w, values))

    rows = []
    for t, steps in enumerate(_groups(keys, stamps)):
        w = np.asarray([float(inc[i]["tslen"]) if "tslen" in names else 1.0 for i in steps])
        w = w / w.sum()
        tin, tout = mean("TOTAL_IN", steps, w), mean("TOTAL_OUT", steps, w)
        rows.append(
            {
                "timestep": t,
                "quantity": "water",
                "total_in": tin / spt,
                "total_out": tout / spt,
                "storage_in": (mean("STO-SS_IN", steps, w) + mean("STO-SY_IN", steps, w)) / spt,
                "storage_out": (mean("STO-SS_OUT", steps, w) + mean("STO-SY_OUT", steps, w)) / spt,
                "percent_error": percent_error(tin, tout, mean("IN-OUT", steps, w)),
            }
        )
    return pd.DataFrame(rows).assign(unit="m3 s-1")


def listing_discrepancies(lst: Path) -> list[float]:
    out, in_model = [], None
    for line in Path(lst).read_text(errors="replace").splitlines():
        head = line.strip().upper()
        if "BUDGET FOR ENTIRE MODEL" in head:
            in_model = head.startswith("VOLUME")
            continue
        if in_model is False or "PERCENT DISCREPANCY" not in line:
            continue
        for part in line.split("PERCENT DISCREPANCY")[1:]:
            token = part.split("=", 1)[1].split()[0] if "=" in part else ""
            try:
                out.append(float(token))
            except ValueError:
                continue
    return out


def grid_connections(folder: Path, sim_name: str):
    grb = folder / f"{sim_name}.disv.grb"
    if not grb.is_file():
        found = sorted(folder.glob("*.disv.grb")) + sorted(folder.glob("*.dis.grb"))
        grb = found[0] if found else None
    if grb is None:
        return None
    from flopy.mf6.utils import MfGrdFile

    grid = MfGrdFile(str(grb), verbose=False)
    ia = np.asarray(grid.ia, dtype=np.int64)
    ja = np.asarray(grid.ja, dtype=np.int64)
    ncpl = (
        int(grid.ncpl) if str(grid.grid_type).upper() == "DISV" else int(grid.nrow) * int(grid.ncol)
    )
    return ia, ja, ncpl, grb, np.asarray(grid.idomain, dtype=np.int8)


def _ja_where(ia: np.ndarray, ja: np.ndarray) -> dict[tuple[int, int], int]:
    rows = np.repeat(np.arange(ia.size - 1, dtype=np.int64), np.diff(ia))
    return {(int(r), int(o)): p for p, (r, o) in enumerate(zip(rows, ja, strict=True))}


def connection_pairs(ia: np.ndarray, ja: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    ia = np.asarray(ia, dtype=np.int64)
    ja = np.asarray(ja, dtype=np.int64)
    rows = np.repeat(np.arange(ia.size - 1, dtype=np.int64), np.diff(ia))
    where = _ja_where(ia, ja)
    pairs = sorted(
        (int(a), int(b), pos)
        for a, b in zip(rows[ja > rows], ja[ja > rows], strict=True)
        if (pos := where.get((int(b), int(a)))) is not None
    )
    if not pairs:
        return np.zeros((0, 2), dtype=np.int32), np.zeros(0, dtype=np.int64)
    cells = np.asarray([(a, b) for a, b, _ in pairs], dtype=np.int32)
    positions = np.asarray([p for _, _, p in pairs], dtype=np.int64)
    return cells, positions


def face_flows(cbc: Path, stamps: list, positions: np.ndarray) -> np.ndarray:
    f, kk, delt = _cbc_index(cbc)
    out = np.full((len(stamps), positions.size), np.nan, dtype=np.float64)
    for g, steps in enumerate(_groups(kk, stamps)):
        weights = delt[steps] / delt[steps].sum()
        acc, found = np.zeros(positions.size), False
        for w, step in zip(weights, steps, strict=True):
            if recs := f.get_data(kstpkper=kk[step], text="FLOW-JA-FACE"):
                acc += w * np.asarray(recs[0], dtype=np.float64).reshape(-1)[positions]
                found = True
        if found:
            out[g] = acc
    return out


def read_obs(obs_path: Path) -> tuple[list[str], list[list[float]]]:
    with obs_path.open("rb") as fh:
        binary = fh.read(4).lower() == b"cont"
    if not binary:
        with obs_path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.reader(fh)
            header = [t.strip().upper() for t in next(reader)]
            return header, [[float(v) for v in raw] for raw in reader if raw]
    from flopy.utils import Mf6Obs

    data = Mf6Obs(str(obs_path), isBinary=True).get_data()
    names = list(data.dtype.names)
    header = ["TIME", *(n.strip().upper() for n in names[1:])]
    return header, [[float(r[n]) for n in names] for r in data]


def rows_matrix(rows: list[list[float]], n_steps: int) -> np.ndarray:
    rows = rows[:n_steps]
    if not rows:
        return np.empty((0, 0), dtype="float64")
    if len({len(r) for r in rows}) == 1:
        return np.asarray(rows, dtype="float64")
    matrix = np.full((len(rows), max(len(r) for r in rows)), np.nan, dtype="float64")
    for t, row in enumerate(rows):
        matrix[t, : len(row)] = row
    return matrix


def _ends_groups(ends, stamps) -> list[tuple[list[int], np.ndarray]]:
    ends_a = np.asarray(ends, dtype=float).reshape(-1)
    lengths = np.diff(np.concatenate(([0.0], ends_a)))
    groups, pos = [], 0
    for closing in stamps:
        limit = float(closing) + 1e-8 * max(1.0, abs(float(closing)))
        start = pos
        while pos < ends_a.size and ends_a[pos] <= limit:
            pos += 1
        w = lengths[start:pos]
        groups.append((list(range(start, pos)), np.ones(1) if w.size <= 1 else w / w.sum()))
    return groups


def _wmean(values: list[float], w: np.ndarray) -> float:
    return float(values[0]) if len(w) == 1 else float(w @ np.asarray(values, dtype=float))


def obs_rows_on_stamps(rows, times, col_index: dict[str, int], mean_positions) -> list[list[float]]:
    time_col = col_index.get("TIME")
    if time_col is None or not rows:
        return [list(row) for row in rows]
    groups = _ends_groups([float(row[time_col]) for row in rows], times)
    if len(rows) == len(groups) and all(len(p) == 1 for p, _ in groups):
        return [list(row) for row in rows]
    means = sorted({int(p) for p in mean_positions})
    filled = [bool(p) for p, _ in groups]
    if any(not here and any(filled[i + 1 :]) for i, here in enumerate(filled)):
        raise SolverError(
            "the obs file does not reach every solver totim, fix its rows or the TDIS periods",
            code="E406",
        )
    if not any(filled) and rows:
        raise SolverError(
            "the first obs time is past every solver totim, fix the obs file or the TDIS periods",
            code="E406",
        )
    out = []
    for positions, weights in groups:
        if not positions:
            break
        block = rows_matrix([rows[i] for i in positions], len(positions))
        row = block[-1].copy()  # a state column keeps the last step of the stamp
        for pos in means:
            if pos < block.shape[1] and pos != time_col:
                row[pos] = float(weights @ block[:, pos])
        out.append(row.tolist())
    return out


def _verify_obs_alignment(rows, times, col_index, n_steps, obs_path) -> None:
    time_col = col_index.get("TIME")
    for t in range(min(n_steps, len(rows)) if time_col is not None else 0):
        csv_time = float(rows[t][time_col])
        if not math.isclose(csv_time, float(times[t]), rel_tol=1e-6, abs_tol=1e-3):
            raise SolverError(
                f"obs {obs_path.name} row {t} time {csv_time} != solver totim {float(times[t])}, "
                "fix the obs file or the TDIS periods",
                code="E406",
            )


def _series_row(station: str, quantity: str, t: int, calendar, value: float, unit: str) -> dict:
    return {
        "station_id": station,
        "variable": quantity,
        "source": "simulated",
        "component": None,
        "timestep": int(t),
        "time": None if calendar is None else calendar[t],
        "value": float(value),
        "unit": unit,
    }


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    except (OSError, json.JSONDecodeError):
        return None


def _rate_positions(entries, col_index: dict[str, int], rates) -> list[int]:
    return [
        col_index[e["obsname"].upper()]
        for e in entries
        if e["quantity"] in rates and e["obsname"].upper() in col_index
    ]


def _lake_meta(folder: Path, name: str) -> dict | None:
    """The `{name}.lak.meta.json` sidecar the build wrote beside the solver files."""
    return _read_json(folder / f"{name}.lak.meta.json")


def _sfr_meta(folder: Path, name: str) -> dict | None:
    """The `{name}.sfr.meta.json` sidecar the build wrote beside the solver files."""
    return _read_json(folder / f"{name}.sfr.meta.json")


def applied_exchange(
    folder: Path, spec: dict, times
) -> dict[str, tuple[list[float], list[float] | None]]:
    path = folder / str(spec.get("budget_bin") or "")
    if not spec.get("budget_bin") or not path.is_file():
        return {}
    entries = spec.get("entries", [])
    lake_ids = list(dict.fromkeys(e["lake_id"] for e in entries))

    masks = {}
    for lake in lake_ids:
        conns = sorted(
            (e for e in entries if e["lake_id"] == lake and e["quantity"] == "lak_connection"),
            key=lambda e: int(e.get("iconn") or 0),
        )
        masks[lake] = np.asarray([e.get("under_dam", False) for e in conns], dtype=bool)
    f, kk, _ = _cbc_index(path)
    totals = {lake: [] for lake in lake_ids}
    vertical = {lake: [] for lake in lake_ids}
    for positions, weights in _ends_groups(np.asarray(f.get_times(), dtype=float), times):
        if not positions:
            break
        step = {lake: [] for lake in lake_ids}
        for pos in positions:
            recs = f.get_data(kstpkper=kk[pos], text="GWF")
            if not recs:
                continue
            flux = np.asarray(recs[0]["q"], dtype=float)
            node = np.asarray(recs[0]["node"], dtype=int)
            for index, lake_id in enumerate(lake_ids, start=1):
                own, mask = flux[node == index], masks[lake_id]
                if mask.size != own.size:
                    return {}
                step[lake_id].append((float(own.sum()), float(own[mask].sum())))
        for lake_id in lake_ids:
            w = weights[: len(step[lake_id])]
            totals[lake_id].append(_wmean([a for a, _ in step[lake_id]], w))
            vertical[lake_id].append(_wmean([b for _, b in step[lake_id]], w))
    return {lake: (totals[lake], vertical[lake] if any(masks[lake]) else None) for lake in lake_ids}


def cutoff_wall_flow(
    folder: Path, sim_name: str, spec: dict, times
) -> dict[str, dict[int, list[float]]]:
    walls = {lake: faces for lake, faces in (spec.get("cutoff_walls") or {}).items() if faces}
    grid = grid_connections(folder, sim_name)
    path = folder / str(spec.get("gwf_budget_bin") or "")
    if not walls or grid is None or not spec.get("gwf_budget_bin") or not path.is_file():
        return {}
    ia, ja, ncpl, _, _ = grid
    where = _ja_where(ia, ja)
    positions: dict[str, dict[int, list[int]]] = {}
    for lake_id, faces in walls.items():
        per_layer = {}
        for layer in range((ia.size - 1) // ncpl):
            hits = [
                p
                for up, down in faces
                if (p := where.get((layer * ncpl + int(down), layer * ncpl + int(up)))) is not None
            ]
            if hits:
                per_layer[layer + 1] = hits
        positions[lake_id] = per_layer
    if not any(positions.values()):
        return {}
    f, kk, _ = _cbc_index(path)
    out = {lake: {layer: [] for layer in layers} for lake, layers in positions.items()}
    for group, weights in _ends_groups(np.asarray(f.get_times(), dtype=float), times):
        if not group:
            break
        per_step: dict[tuple[str, int], list[float]] = {}
        for pos in group:
            if not (recs := f.get_data(kstpkper=kk[pos], text="FLOW-JA-FACE")):
                continue
            flowja = np.asarray(recs[0], dtype=np.float64).reshape(-1)
            for lake_id, layers in positions.items():
                for layer, hits in layers.items():
                    per_step.setdefault((lake_id, layer), []).append(
                        float(flowja[np.asarray(hits, int)].sum())
                    )
        for (lake_id, layer), values in per_step.items():
            out[lake_id][layer].append(_wmean(values, weights[: len(values)]))
    return out


def _obs_on_stamps(folder: Path, name: str, spec, times, rates):
    obs_path = folder / str(spec["obs_file"]) if spec is not None else None
    if obs_path is None or not obs_path.is_file():
        return None
    header, rows = read_obs(obs_path)
    if not rows:
        return None
    col_index = {h: i for i, h in enumerate(header)}
    entries = spec.get("entries", [])
    rows = obs_rows_on_stamps(rows, times, col_index, _rate_positions(entries, col_index, rates))
    n_steps = min(len(rows), len(times))
    if n_steps == 0:
        return None
    _verify_obs_alignment(rows, times, col_index, n_steps, obs_path)
    return spec, entries, col_index, rows, n_steps, obs_path


def lake_records(folder, name, sim_name, native, times, spt, calendar):
    """The lake series rows, the lak_gwf budget rows, the final lake stages."""
    got = _obs_on_stamps(folder, name, _lake_meta(folder, name), times, LAKE_RATES)
    if got is None:
        return [], [], []
    spec, entries, col_index, rows, n_steps, _obs = got
    lake_ids = list(dict.fromkeys(e["lake_id"] for e in entries))
    exchange = applied_exchange(folder, spec, list(times[:n_steps]))
    series: list[dict] = []
    budgets: list[dict] = []
    for lake_id in lake_ids:
        station = f"lake:{lake_id}"
        scalar = [
            e
            for e in entries
            if e["lake_id"] == lake_id
            and e.get("iconn") is None
            and e["quantity"] != "lak_connection"
        ]
        for t in range(n_steps):
            row = rows[t]
            by_quantity: dict[str, float] = {}
            for entry in scalar:
                pos = col_index.get(entry["obsname"].upper())
                if pos is None or pos >= len(row):
                    continue
                value = float(row[pos])
                if abs(value) > OBS_NO_DATA:
                    value = 0.0
                if entry["quantity"] in LAKE_RATES:
                    value /= spt
                if entry["quantity"] in LAKE_NEGATED:
                    value = -value
                by_quantity[entry["quantity"]] = by_quantity.get(entry["quantity"], 0.0) + value
            for quantity, value in by_quantity.items():
                unit = LAKE_UNITS.get(quantity, "m3 s-1")
                series.append(_series_row(station, quantity, t, calendar, value, unit))
            applied = exchange.get(lake_id)
            if applied is not None and t < len(applied[0]):
                value = applied[0][t] / spt
                series.append(_series_row(station, "gwf_exchange", t, calendar, value, "m3 s-1"))
                if applied[1] is not None:
                    series.append(
                        _series_row(
                            station,
                            "lake_bed_vertical_exchange",
                            t,
                            calendar,
                            applied[1][t] / spt,
                            "m3 s-1",
                        )
                    )
                budgets.append(_bdict(t, station, "lak_gwf", value))
    walls = cutoff_wall_flow(folder, sim_name, spec, list(times[:n_steps]))
    for lake_id, layers in walls.items():
        station = f"lake:{lake_id}"
        for t in range(n_steps):
            total = 0.0
            for layer, values in sorted(layers.items()):
                if t < len(values):
                    total += values[t] / spt
                    series.append(
                        _series_row(
                            f"{station}:layer{layer}",
                            "cutoff_wall_flow",
                            t,
                            calendar,
                            values[t] / spt,
                            "m3 s-1",
                        )
                    )
            series.append(_series_row(station, "cutoff_wall_flow", t, calendar, total, "m3 s-1"))
    return series, budgets, final_lake_stages(folder, name, lake_ids)


def final_lake_stages(folder: Path, name: str, lake_ids: list[str]) -> list[float]:
    import flopy

    found = sorted(folder.glob(f"{name}*.lak.stage")) or sorted(folder.glob("*.lak.stage"))
    if not found or not lake_ids:
        return []
    f = flopy.utils.HeadFile(str(found[0]), text="STAGE", precision="double")
    try:
        times = f.get_times()
        last = (
            np.asarray(f.get_data(totim=times[-1]), dtype=np.float64).reshape(-1)
            if times
            else np.zeros(0)
        )
    finally:
        f.close()
    if last.size != len(lake_ids):
        raise SolverError(
            f"{found[0].name} holds {last.size} lake stage(s), the run declares {len(lake_ids)}: "
            f"{lake_ids}, check the LAK package",
            code="E406",
        )
    return [float(v) for v in last]


def _sfr_obs(folder: Path, name: str, native, times):
    got = _obs_on_stamps(folder, name, _sfr_meta(folder, name), times, SFR_RATES)
    if got is None:
        return None
    spec, entries, col_index, rows, n_steps, _obs = got
    return spec, entries, col_index, rows_matrix(rows, n_steps), n_steps


def sfr_records(folder, name, native, times, spt, calendar):
    """The reach series rows, the sfr_gwf budget rows, the sfr_reaches rows."""
    got = _sfr_obs(folder, name, native, times)
    if got is None:
        return [], [], None
    spec, entries, col_index, matrix, n_steps = got
    network_id = str(spec.get("network_id") or "net0")
    series: list[dict] = []
    for entry in entries:
        pos = col_index.get(entry["obsname"].upper())
        if pos is None or pos >= matrix.shape[1]:
            continue
        steps = np.flatnonzero(~np.isnan(matrix[:, pos]))
        if steps.size == 0:
            continue
        values = matrix[steps, pos]
        if entry["quantity"] in SFR_RATES:
            values = values / spt
        if entry["quantity"] in SFR_NEGATED:
            values = -values
        station = f"{entry.get('network_id') or network_id}:{int(entry['reach']) + 1}"
        unit = SFR_UNITS.get(entry["quantity"], "m3 s-1")
        for t, value in zip(steps, values, strict=True):
            series.append(_series_row(station, entry["quantity"], int(t), calendar, value, unit))
    budgets: list[dict] = []
    gw_pos = _rate_positions(
        [e for e in entries if e["quantity"] == "gw_exchange"], col_index, {"gw_exchange"}
    )
    if gw_pos:
        totals = -np.nansum(matrix[:, gw_pos], axis=1) / spt
        budgets += [
            _bdict(t, f"sfr:{network_id}", "sfr_gwf", float(v)) for t, v in enumerate(totals)
        ]
    reaches = None
    if spec.get("reaches"):
        keys = (
            "cell2d",
            "layer",
            "rtp",
            "rbth",
            "rlen",
            "rwid",
            "rgrd",
            "rhk",
            "manning",
            "strahler",
            "ustrf",
        )

        def reach_row(r):
            row = {
                "reach_id": f"{network_id}:{int(r['ifno']) + 1}",
                "network_id": network_id,
                "reach": int(r["ifno"]) + 1,
                "downstream": [int(d) + 1 for d in r["downstream"]],
            }
            for k in keys:
                row[k] = (
                    r.get(k)
                    if k in ("cell2d", "layer")
                    else int(r[k])
                    if k == "strahler"
                    else float(r[k])
                )
            return row

        reaches = [reach_row(r) for r in spec["reaches"]]
    return series, budgets, reaches


def reach_flow_by_cell(
    folder: Path, name: str, native, times, spt: float
) -> dict[int, np.ndarray] | None:
    got = _sfr_obs(folder, name, native, times)
    if got is None:
        return None
    spec, entries, col_index, matrix, n_steps = got
    cell_by_reach = {
        int(r["ifno"]): r.get("cell2d")
        for r in spec.get("reaches", [])
        if r.get("cell2d") is not None
    }
    by_cell: dict[int, np.ndarray] = {}
    for entry in entries:
        if entry["quantity"] != "downstream_flow":
            continue
        cell = cell_by_reach.get(int(entry["reach"]))
        pos = col_index.get(entry["obsname"].upper())
        if cell is None or pos is None or pos >= matrix.shape[1]:
            continue
        series = -np.nan_to_num(matrix[:, pos], nan=0.0) / spt
        known = by_cell.get(int(cell))
        if known is None or float(np.nansum(series)) > float(np.nansum(known)):
            by_cell[int(cell)] = series
    return by_cell or None


def _flat_cell(grid, cell: tuple[int, int, int]) -> int:
    _, row, col = (int(v) for v in cell)
    if grid.shape is not None:
        nrow, ncol = grid.shape
        if not (0 <= row < nrow and 0 <= col < ncol):
            raise SolverError(f"cell {(row, col)} is outside the {nrow} x {ncol} grid", code="E407")
        return row * ncol + col
    if row != 0:
        raise SolverError(f"unstructured mesh cell row must be 0, got row={row}", code="E407")
    return col


def _opened(sim: Sim):
    nat = sim.native
    folder = Path(sim.folder)
    name = str(nat["name"])
    sim_name = str(nat.get("sim_name") or name)
    model = sim.model
    nlay, n = model.column.botm.shape
    hds = folder / f"{name}.hds"
    if not hds.is_file():
        raise SolverError(f"no {name}.hds in {folder}, run the solver first", code="E406")
    head, times, stamps = heads(hds, nlay, n)
    tdis = folder / f"{name}.tdis"
    if not tdis.is_file() and (others := sorted(folder.glob("*.tdis"))):
        tdis = others[0]
    spt = 1.0
    for line in tdis.read_text(errors="replace").splitlines() if tdis.is_file() else []:
        tokens = line.split()
        if len(tokens) >= 2 and tokens[0].upper() == "TIME_UNITS":
            spt = TIME_UNIT_SECONDS.get(tokens[1].upper(), 1.0)
    return nat, folder, name, sim_name, model, nlay, n, head, times, stamps, spt


def write(sim: Sim, store, keep: frozenset[str] | None = None) -> None:
    """Every output of a MODFLOW 6 flow run, read from sim.folder, into the store."""
    import pandas as pd

    def kept(field: str) -> bool:
        return keep is None or field in keep

    nat, folder, name, sim_name, model, nlay, n, head, times, stamps, spt = _opened(sim)
    n_saved = head.shape[0]
    store.write_time(ends_epoch_s(model.time)[:n_saved])
    if kept("head"):
        store.write_field("head", head)
    cbc = folder / f"{name}.cbc"
    descent = getattr(model, "descent", None)
    basin = getattr(descent, "basin", None) if descent is not None else None
    catchment = None
    if basin is not None and getattr(descent, "basin_rule", "") != "largest_basin":
        mask = np.asarray(basin, dtype=bool).reshape(-1)
        catchment = mask if mask.size == n and mask.any() else None
    terms, order, brows = budget(cbc, stamps, nlay, n, catchment) if cbc.is_file() else ({}, [], [])
    roles = _read_json(folder / f"{name}.chd_roles.json") or {}
    stream_cells = roles.get("cells_by_role", {}).get("stream") or []
    stream_chd = (
        np.isin(np.arange(n), np.asarray(stream_cells, dtype=int))
        if stream_cells and int(roles.get("n_cells", n)) == n
        else None
    )
    for term in order:
        if kept(term):
            store.write_field(term, terms[term])
        if term == "constant_head" and stream_chd is not None and kept("constant_head_stream"):
            store.write_field(
                "constant_head_stream", np.where(stream_chd[None, None, :], terms[term], 0.0)
            )
    grid = grid_connections(folder, sim_name) if cbc.is_file() or kept("idomain") else None
    if cbc.is_file() and kept("face_flow") and grid is not None:
        cells, positions = connection_pairs(grid[0], grid[1])
        if cells.shape[0]:
            store.write_field("face_flow", face_flows(cbc, stamps, positions))
            if keep is not None and "connection_cells" in keep:
                store.write_field("connection_cells", cells)
    if kept("idomain"):
        src = grid[4] if grid is not None else model.column.idomain
        store.write_field("idomain", np.asarray(src, dtype=np.int8).reshape(nlay, n))
    if kept("layer_thickness"):
        store.write_field("layer_thickness", np.asarray(model.column.thickness, dtype=np.float64))
    sidecar = folder / f"{name}.flow_properties.npz"
    if sidecar.is_file():
        with np.load(sidecar, allow_pickle=False) as payload:
            for field in payload.files:
                values = np.asarray(payload[field], dtype=np.float64)
                if values.ndim == 2 and values.shape[1] == n and kept(field):
                    store.write_field(field, values)
    if terms:
        cols = ["timestep", "zone_id", "component", "flux_in", "flux_out"]
        store.write_table("budgets", pd.DataFrame(brows, columns=cols).assign(unit="m3 s-1"))
    lst = folder / f"{sim_name}.lst"
    if lst.is_file():
        store.write_table("mass_balance", listing_balance(lst, stamps, spt))
        found = listing_discrepancies(lst)
        metrics_rows = []
        if found:
            metrics_rows.append(("water_budget_percent_discrepancy", found[-1]))
            metrics_rows.append(("water_budget_worst_percent_discrepancy", max(found, key=abs)))
        pumped = wells_pumped_percent(cbc, model, n) if cbc.is_file() else None
        if pumped is not None:
            metrics_rows.append(("wells_pumped_percent", pumped))
        if metrics_rows:
            store.write_table(
                "metrics",
                pd.DataFrame(metrics_rows, columns=["metric", "value"]).assign(
                    station_id=None, variable="runtime"
                ),
            )
    cal = ends_epoch_s(model.time)[:n_saved]
    calendar = cal.astype("datetime64[s]").astype("datetime64[ms]") if model.time.dated else None
    lake_series, lake_budgets, stages = lake_records(
        folder, name, sim_name, nat, list(times), spt, calendar
    )
    sfr_series, sfr_budgets, reaches = sfr_records(folder, name, nat, list(times), spt, calendar)
    for table, frame in (
        ("timeseries", lake_series),
        ("budgets", lake_budgets),
        ("timeseries", sfr_series),
        ("budgets", sfr_budgets),
    ):
        if frame:
            store.write_table(table, pd.DataFrame(frame))
    if reaches is not None:
        store.write_table("sfr_reaches", pd.DataFrame(reaches))
    at = str(model.time.ends[-1].astype("datetime64[s]")) if model.time.dated else None
    store.write_state("head", head[-1], {"at": at})
    stages = np.asarray(stages, dtype=np.float64)
    store.write_state("lake_stage", stages, {"at": at})
    if stages.size:
        store.write_state("lake_state_final/stage", stages)


def observe(sim: Sim, requests) -> dict[str, np.ndarray]:
    """One batch of `solvers.Request`: head, discharge, lake series, budget term."""
    from hydromodpy.budget import outflow_per_cell
    from hydromodpy.store import mask_sentinels

    nat, folder, name, sim_name, model, nlay, n, head, times, stamps, spt = _opened(sim)
    grid = model.grid
    cbc = folder / f"{name}.cbc"
    terms, _, _ = budget(cbc, stamps, nlay, n) if cbc.is_file() else ({}, [], [])
    out: dict[str, np.ndarray] = {}
    for request in requests:
        mode = request.times
        idx = (
            list(range(head.shape[0]))
            if mode in ("all", None)
            else [head.shape[0] - 1]
            if mode == "last"
            else [int(i) for i in mode]
        )
        if request.name == "head" and request.support in ("cell", "station"):
            if request.cell is None:
                raise SolverError(
                    f"a head request needs a cell, {request.id!r} has none", code="E407"
                )
            flat = _flat_cell(grid, request.cell)
            out[request.id] = mask_sentinels(
                np.asarray([head[i, request.cell[0], flat] for i in idx], float)
            )
        elif request.name == "discharge" and request.support == "domain":
            if "drain" not in terms:
                raise SolverError(
                    "the budget of this run holds no drain term, add a DRN package or observe "
                    "a term the run writes",
                    code="E406",
                )
            q = terms["drain"] + terms.get("drain_to_mover", 0.0)
            out[request.id] = outflow_per_cell(q)[idx].sum(axis=-1)
        elif request.name == "discharge" and request.support == "reach":
            by_cell = reach_flow_by_cell(folder, name, nat, list(times), spt)
            spec = _sfr_meta(folder, name) or {}
            text = str(request.key)
            ifno = int(text.rpartition(":")[2] if ":" in text else text) - 1
            cell = next(
                (r.get("cell2d") for r in spec.get("reaches", []) if int(r["ifno"]) == ifno), None
            )
            if by_cell is None or cell is None or cell not in by_cell:
                raise SolverError(
                    f"no SFR reach under {request.key!r} in {folder}, check the reach id against "
                    "the sfr meta file",
                    code="E406",
                )
            out[request.id] = np.asarray(by_cell[cell], dtype=np.float64)[idx]
        elif request.support == "lake":
            series, _, _ = lake_records(folder, name, sim_name, nat, list(times), spt, None)
            station = f"lake:{request.key}"
            values = [
                row["value"]
                for row in series
                if row["station_id"] == station and row["variable"] == request.name
            ]
            if not values:
                raise SolverError(
                    f"no {request.name!r} series for lake {request.key!r}, check the lake obs "
                    "entries of the run",
                    code="E406",
                )
            out[request.id] = np.asarray(values, dtype=np.float64)[idx]
        elif request.name in terms:
            stack = terms[request.name]
            if request.support == "domain":
                out[request.id] = stack[idx].sum(axis=(1, 2))
            elif request.support in ("cell", "station") and request.cell is not None:
                out[request.id] = stack[idx][:, :, _flat_cell(grid, request.cell)].sum(axis=1)
            else:
                raise SolverError(
                    f"a budget term on support {request.support!r} needs a cell", code="E407"
                )
        else:
            raise SolverError(
                f"modflow6 cannot observe {request.name!r} on support {request.support!r}",
                code="E407",
            )
    return out


def locate(sim: Sim, x: float, y: float) -> tuple[int, int, int] | None:
    import shapely
    from scipy.spatial import cKDTree

    from hydromodpy.grid import cell_polygons
    from hydromodpy.grid import locate as grid_locate

    grid = sim.model.grid
    point = np.array([[float(x), float(y)]])
    idx = int(grid_locate(grid, point)[0])
    if idx < 0:
        near = int(cKDTree(grid.centres).query(point)[1][0])
        polygon = cell_polygons(grid.vertices, grid.cells)[near]
        if float(shapely.distance(polygon, shapely.points(float(x), float(y)))) > float(
            np.sqrt(grid.area[near])
        ):
            return None
        idx = near
    layer = column_top_active(sim.model.column.idomain)[idx]
    return (max(int(layer), 0), 0, idx)


def top_active_layer(sim: Sim, row: int, col: int) -> int | None:
    grid = sim.model.grid
    layers = column_top_active(sim.model.column.idomain)
    if grid.shape is not None:
        nrow, ncol = grid.shape
        if not (0 <= row < nrow and 0 <= col < ncol):
            return None
        cell = row * ncol + col
    elif row != 0 or not 0 <= col < layers.size:
        return None
    else:
        cell = col
    return max(int(layers[cell]), 0)
