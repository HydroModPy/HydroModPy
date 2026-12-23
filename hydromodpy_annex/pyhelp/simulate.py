# -----------------------------------------------------------------------------
# Copyright (c) 2023 Alexandre Gauvain, Ronan Abhervé, Jean-Raynald de Dreuzy
#
# This program and the accompanying materials are made available under the
# terms of the Eclipse Public License 2.0 which is available at
# http://www.eclipse.org/legal/epl-2.0, or the Apache License, Version 2.0
# which is available at https://www.apache.org/licenses/LICENSE-2.0.
#
# SPDX-License-Identifier: EPL-2.0 OR Apache-2.0
# -----------------------------------------------------------------------------
# -----------------------------------------------------------------------------
# Copyright © PyHelp Project Contributors
# https://github.com/cgq-qgc/pyhelp
#
# This file is part of PyHELP.
# Licensed under the terms of the MIT License.
# -----------------------------------------------------------------------------

"""Write the HELP input files, run the cells, read the HELP outputs.

HELP reads five files per cell: D4 the daily precipitation, D7 the daily air
temperature, D13 the daily solar radiation, D10 the soil and design data (one block
per layer) and D11 the evapotranspiration data. All are fixed-width text in the
formats of the HELP 3.07 READIN subroutine, reproduced here line for line. `run` writes
those files under `<workdir>/help_input_files/`, runs the HELP3O Fortran extension once
per cell in a dedicated spawned worker process, and reads the daily and monthly blocks of
each `<cid>.OUT` back.

The Dataset `run` returns is the daily water budget in mm/day on the (time, y, x) grid
of the input grid: precip, runoff, evapo, drainage (the sum of the lateral drainage of
every draining layer) and recharge (the percolation below the last layer). Cells with
run = 0 or no layer hold NaN everywhere, and no mean or sum over the grid counts them.
The Dataset also carries the water storage of each run cell at the start and at the
end of the simulation, in cm, so `pyhelp.water_balance` reads the Dataset alone.
"""

from __future__ import annotations

import calendar
import csv
import multiprocessing as mp
import re
import shutil
from multiprocessing.connection import wait
from pathlib import Path

import numpy as np
import pandas as pd

from hydromodpy.errors import DataError, SolverError, UsageError

from .binary import help3o, install
from .weather import EXT_SERIES, Weather, check_weather, nearest_column, write_weather_files

# Bounds of the HELP inputs, from the READIN subroutine of the HELP 3.07 source.
MIN_EDEPTH_CM = 3.0  # minimum evaporative zone depth, cm
MAX_EDEPTH_CM = 80.0  # maximum evaporative zone depth, cm
MIN_THICK_CM = 10.0  # minimum layer thickness, cm
CELL_AREA_M2 = 6.25  # area of the cell projected on the horizontal plane, m2
MAX_PATH_CHARS = 260  # the Fortran run_simulation takes string(len=260) file paths
LAYER_TYPES = (1, 2, 3, 4)  # HELP layer types: vertical, lateral drainage, barrier, both
MIN_CN = 0.0  # minimum curve number of the D10 runoff
MAX_CN = 100.0  # maximum curve number of the D10 runoff
MISSING_VALUE = -9999.0  # the missing-data code of the input grid

DAILY_VARS = ("precip", "runoff", "evapo", "drainage", "recharge")
"""The daily variables of the Dataset `run` returns, all in mm/day."""

_DAILY_KEYS = {
    "precip": "rain",
    "runoff": "runoff",
    "evapo": "et",
    "drainage": "drain",
    "recharge": "leak_last",
}

BASE_COLUMNS = ("cid", "lat_dd", "lon_dd", "x", "y", "run", "context")
"""The columns of the grid every HELP run reads."""

SOIL_COLUMNS = (
    "nlayer",
    "EZD",
    "LAI",
    "CN",
    "growth_start",
    "growth_end",
    "wind",
    "hum1",
    "hum2",
    "hum3",
    "hum4",
)
"""The soil and vegetation columns of the grid every HELP run reads."""

LAYER_COLUMN_KEYS = ("lay_type", "thick", "poro", "fc", "wp", "ksat", "dist_dr", "slope")
"""The per-layer column prefixes of the grid, suffixed by the layer number."""


def _check_grid_columns(grid: pd.DataFrame) -> None:
    """Refuse a grid that misses a column the HELP input files read."""
    missing = [c for c in (*BASE_COLUMNS, *SOIL_COLUMNS) if c not in grid.columns]
    if missing:
        raise DataError(
            f"the grid holds no column {missing[0]}: give the columns pyhelp.cells returns",
            code="E201",
        )
    nlayer_max = int(grid["nlayer"].max())
    for i in range(1, nlayer_max + 1):
        missing = [f"{key}{i}" for key in LAYER_COLUMN_KEYS if f"{key}{i}" not in grid.columns]
        if missing:
            raise DataError(
                f"the grid holds no column {missing[0]} for layer {i}: give the layer "
                "columns pyhelp.cells returns",
                code="E201",
            )


def d11_lines(row: pd.Series) -> list[str]:
    """The D11 evapotranspiration file of one cell: the station, then the PET parameters."""
    try:
        city = str(int(row["cid"]))
    except ValueError:
        city = str(row["cid"])
    edepth = min(max(float(row["EZD"]), MIN_EDEPTH_CM), MAX_EDEPTH_CM)
    return [
        f"{2:>2}",
        f"{city:<40}",
        (
            f"{float(row['lat_dd']):<10.2f}"
            f"{int(row['growth_start']):>4}"
            f"{int(row['growth_end']):>4}"
            f"{float(row['LAI']):>7.2f}"
            f"{edepth:>8.1f}"
            f"{float(row['wind']):>5.1f}"
            f"{float(row['hum1']):>5.1f}"
            f"{float(row['hum2']):>5.1f}"
            f"{float(row['hum3']):>5.1f}"
            f"{float(row['hum4']):>5.1f}"
        ),
    ]


def d10_lines(row: pd.Series) -> list[str]:
    """The D10 soil and design file of one cell: title, runoff, then one block per layer."""
    try:
        title = str(int(row["cid"]))
    except ValueError:
        title = str(row["cid"])
    lines = [
        f"{title:<60}",
        f"{2:>2}{0:>2}{0:>10.0f}{CELL_AREA_M2:>10.0f}{100:>6.0f}{1:>2}",
        f"{float(row['CN']):>7.0f}",
    ]
    for i in range(1, int(row["nlayer"]) + 1):
        lay_type = int(row[f"lay_type{i}"])
        if lay_type not in LAYER_TYPES:
            raise DataError(
                f"cell {row['cid']} layer {i} holds lay_type {lay_type}, HELP reads 1 to 4: "
                "give 1 (vertical percolation), 2 (lateral drainage), 3 (barrier) or 4",
                code="E201",
            )
        values = [float(row[f"{key}{i}"]) for key in LAYER_COLUMN_KEYS[2:]]
        if any(value == MISSING_VALUE for value in [float(row[f"thick{i}"]), *values]):
            raise DataError(
                f"cell {row['cid']} layer {i} holds -9999, the missing-data code: give the "
                "layer properties, or set run = 0 for this cell",
                code="E201",
            )
        thick = max(float(row[f"thick{i}"]), MIN_THICK_CM)
        poro, fc, wp, ksat, dist_dr, slope = values
        lines.append(
            f"{lay_type:>2}{thick:>7.0f}{0:>4}{poro:>6.3f}{fc:>6.3f}{wp:>6.3f}{'':>6}{ksat:>16.14f}"
        )
        lines.append(
            f"{dist_dr:>7.0f}{slope:>6.2f}{'':>6}{0:>3}{'':>13}{'':>7}{'':>7}{'':>2}{'':>14}"
        )
    return lines


def _write_lines(filename: Path, lines: list[str]) -> None:
    with Path(filename).open("w", encoding="utf-8", newline="") as fh:
        for line in lines:
            fh.write(line + "\n")


def _with_ids(grid: pd.DataFrame) -> pd.DataFrame:
    """The grid with its `cid` as texts, each one used once: a CSV gives them back as numbers."""
    cid = grid["cid"]
    if pd.api.types.is_float_dtype(cid) and (cid % 1 == 0).all():
        cid = cid.astype("int64")
    cid = cid.astype(str)
    if cid.duplicated().any():
        raise DataError(
            f"the cell {cid[cid.duplicated()].iloc[0]} is on several rows of the grid: give each "
            "row its own cid",
            code="E201",
        )
    return grid.assign(cid=cid)


def write_input_files(
    grid: pd.DataFrame,
    weather: Weather,
    workdir: str | Path,
    *,
    sf_edepth: float = 1.0,
    sf_ulai: float = 1.0,
    sf_cn: float = 1.0,
) -> dict[str, tuple[Path, ...]]:
    """Write the D4, D7, D13, D10 and D11 files of every runnable cell under *workdir*.

    The scale factors multiply the evaporative zone depth, the leaf area index and the
    curve number of the whole grid. The weather files are written once per distinct set
    of nearest weather points, one point per variable on its own grid, in
    `help_input_files/weather_input_files/`, named by the rank of the point in its
    series. Returns, per cell id, the paths of its D4, D7, D13, D11, D10 and OUT files,
    in this order.
    """
    for name, factor in (("sf_edepth", sf_edepth), ("sf_ulai", sf_ulai), ("sf_cn", sf_cn)):
        if factor < 0:
            raise DataError(
                f"{name} = {factor} is negative: a scale factor is 0 or more", code="E201"
            )
    _check_grid_columns(grid)
    grid = _with_ids(grid)
    water_run = grid[(grid["run"] == 1) & (grid["context"] == 0)]
    if len(water_run):
        raise DataError(
            f"cell {water_run['cid'].iloc[0]} is surface water (context = 0) and run = 1: "
            "surface water cells are not run in HELP, set run = 0",
            code="E201",
        )
    scaled = grid.copy()
    scaled["EZD"] = scaled["EZD"] * sf_edepth
    scaled["LAI"] = scaled["LAI"] * sf_ulai
    scaled["CN"] = scaled["CN"] * sf_cn

    inputdir = Path(workdir) / "help_input_files"
    shutil.rmtree(inputdir, ignore_errors=True)
    (inputdir / ".temp").mkdir(parents=True)
    d10d11 = inputdir / "d10d11_input_files"
    d10d11.mkdir()
    weather_dir = inputdir / "weather_input_files"

    paths = {}
    weather_files = {}
    runnable = scaled[(scaled["run"] == 1) & (scaled["nlayer"] > 0)]
    for _, row in runnable.iterrows():
        cid = str(row["cid"])
        cn = float(row["CN"])
        if not MIN_CN <= cn <= MAX_CN:
            raise DataError(
                f"cell {cid} holds CN = {cn:g} after sf_cn, HELP reads 0 to 100: lower CN or sf_cn",
                code="E201",
            )
        points = {
            ext: nearest_column(getattr(weather, attr), float(row["lat_dd"]), float(row["lon_dd"]))
            for ext, attr in EXT_SERIES.items()
        }
        key = tuple(sorted(points.items()))
        if key not in weather_files:
            weather_files[key] = write_weather_files(weather, weather_dir, points)
        d4, d7, d13 = (weather_files[key][ext] for ext in ("D4", "D7", "D13"))
        d10 = d10d11 / f"{cid}.D10"
        d11 = d10d11 / f"{cid}.D11"
        _write_lines(d10, d10_lines(row))
        _write_lines(d11, d11_lines(row))
        paths[cid] = (d4, d7, d13, d11, d10, inputdir / ".temp" / f"{cid}.OUT")
    return paths


def _check_paths(paths: dict[str, tuple[Path, ...]]) -> None:
    """Refuse the paths the Fortran cannot take, before any worker starts."""
    for cid, files in paths.items():
        for path in files:
            text = str(path)
            try:
                text.encode("ascii")
            except UnicodeEncodeError:
                raise DataError(
                    f"cell {cid}: the path {text} is not ASCII, the HELP Fortran reads file "
                    "names as C strings: move the workdir",
                    code="E201",
                ) from None
            if len(text) > MAX_PATH_CHARS:
                raise DataError(
                    f"cell {cid}: the path of {path.name} is {len(text)} characters, the HELP "
                    f"Fortran reads at most {MAX_PATH_CHARS}: shorten the workdir",
                    code="E201",
                )


def _run_cell_process(conn, args) -> None:
    """Run one cell in this worker process and report the outcome on *conn*."""
    conn.send(("started", None))
    try:
        help3o().run_simulation(*args)
    except BaseException as exc:
        try:
            conn.send(("error", exc))
        except Exception:
            conn.send(("error", RuntimeError(repr(exc))))
    else:
        conn.send(("ok", None))


def _run_cells(cells: dict[str, tuple], workdir: Path, processes: int) -> None:
    """Run every cell in its own spawned worker process, one cell per process.

    A worker that raises gives one error naming the cell and the reason; a worker that
    stops without answering (a Fortran stop ends its process) gives one error naming the
    cell and its exit code.
    """
    ctx = mp.get_context("spawn")
    pending = list(cells.items())
    running: list[tuple] = []
    try:
        while pending or running:
            while pending and len(running) < processes:
                cid, args = pending.pop(0)
                recv, send = ctx.Pipe(duplex=False)
                proc = ctx.Process(target=_run_cell_process, args=(send, args))
                proc.start()
                send.close()
                running.append((proc, recv, cid))
            ready = wait([proc.sentinel for proc, _, _ in running])
            for entry in [e for e in running if e[0].sentinel in ready]:
                proc, recv, cid = entry
                proc.join()
                status, payload = "never", None
                try:
                    status, _ = recv.recv()
                    status, payload = recv.recv()
                except (EOFError, OSError):
                    if status == "started":
                        status, payload = "stopped", proc.exitcode
                recv.close()
                running.remove(entry)
                if status == "error":
                    raise SolverError(f"cell {cid} did not run: {payload}", code="E403")
                if status == "never":
                    raise UsageError(
                        "the process of a cell loads the script that calls pyhelp.run and it did "
                        "not reach the cell: write the call in a file, under "
                        '`if __name__ == "__main__":`',
                        code="E001",
                    )
                if status == "stopped":
                    raise SolverError(
                        f"cell {cid} stopped in its worker process (exit code {payload}) "
                        "before writing its result: check its D4, D7, D13, D10 and D11 "
                        f"files under {workdir}",
                        code="E403",
                    )
    finally:
        for proc, _, _ in running:
            proc.terminate()
            proc.join()


def run(
    grid: pd.DataFrame,
    weather: Weather,
    workdir: str | Path,
    *,
    processes: int = 4,
    tfsoil: float = -1.0,
    sf_edepth: float = 1.0,
    sf_ulai: float = 1.0,
    sf_cn: float = 1.0,
):
    """Run HELP on every runnable cell of *grid* and return the daily budget Dataset.

    Parameters
    ----------
    grid : the DataFrame `pyhelp.cells` returns (or one the user edited): columns cid,
        lat_dd, lon_dd, x, y, run, context and the soil columns. Cells with run = 1 and
        at least one layer are simulated, the others stay NaN.
    weather : the `Weather` of the period, every year complete and consecutive.
    workdir : the folder the HELP input files and the .OUT results are written to.
    processes : the number of cells simulated at the same time, one worker process each.
    tfsoil : the air temperature in degrees Celsius below which the soil is freezing;
        the default -1 is the one of the HELP example runner.
    sf_edepth, sf_ulai, sf_cn : scale factors on the evaporative zone depth, the leaf
        area index and the curve number of the whole grid.

    Returns
    -------
    xarray.Dataset
        Variables precip, runoff, evapo, drainage and recharge in mm/day on the
        (time, y, x) grid of the input grid, plus storage_start and storage_end in cm
        on (y, x). The attributes carry the CRS and the affine transform of the grid
        (for `pyhelp.write_recharge`). Every cell runs in its own worker process, so a
        Fortran stop in one cell never touches this process. This process loads the script
        again, so a script calls `run` under `if __name__ == "__main__":`.
    """
    if processes < 1:
        raise DataError(f"processes = {processes}: give 1 or more", code="E201")
    check_weather(weather)
    workdir = Path(workdir)
    _check_grid_columns(grid)
    grid = _with_ids(grid)
    paths = write_input_files(
        grid, weather, workdir, sf_edepth=sf_edepth, sf_ulai=sf_ulai, sf_cn=sf_cn
    )
    if not paths:
        raise DataError(
            "no cell of the grid is runnable: set run = 1 and nlayer > 0 on at least one row",
            code="E201",
        )
    _check_paths(paths)
    years = weather.precip.index.year
    simu_nyear = int(years.max() - years.min() + 1)
    tfsoil_f = tfsoil * 1.8 + 32  # the Fortran reads Fahrenheit
    cells = {cid: (*files, 1, 1, 0, 0, 2, simu_nyear, tfsoil_f) for cid, files in paths.items()}
    install()  # verify and cache the binary in the parent, the workers load it themselves
    _run_cells(cells, workdir, processes)

    daily = {cid: read_daily_out(files[5]) for cid, files in paths.items()}
    storage = {cid: read_storage_out(files[5]) for cid, files in paths.items()}
    return _daily_dataset(grid, daily, storage, workdir)


def _daily_dataset(
    grid: pd.DataFrame,
    daily: dict[str, dict],
    storage: dict[str, tuple[float, float]],
    workdir: Path,
):
    """Assemble the per-cell daily outputs into one (time, y, x) Dataset."""
    import xarray as xr

    first = next(iter(daily.values()))
    dates = pd.DatetimeIndex(
        [
            pd.Timestamp(int(y), 1, 1) + pd.Timedelta(int(d) - 1, unit="D")
            for y, d in zip(first["years"], first["days"], strict=True)
        ],
        name="time",
    )
    xs = np.sort(grid["x"].unique())
    ys = np.sort(pd.unique(grid["y"].to_numpy()))
    x_of = {
        cid: int(np.searchsorted(xs, row["x"])) for cid, row in grid.set_index("cid").iterrows()
    }
    y_of = {
        cid: int(np.nonzero(ys == row["y"])[0][0]) for cid, row in grid.set_index("cid").iterrows()
    }

    data = {}
    for var, key in _DAILY_KEYS.items():
        cube = np.full((len(dates), len(ys), len(xs)), np.nan, dtype="float32")
        for cid, out in daily.items():
            if len(out["days"]) != len(dates):
                raise DataError(
                    f"cell {cid} returned {len(out['days'])} days and the weather holds "
                    f"{len(dates)}: the simulation period and the weather do not match",
                    code="E201",
                )
            cube[:, y_of[cid], x_of[cid]] = np.asarray(out[key], dtype="float32")
        data[var] = (("time", "y", "x"), cube)
    ds = xr.Dataset(data, coords={"time": dates, "y": ys, "x": xs})
    cid_grid = np.full((len(ys), len(xs)), "", dtype="<U32")
    storage_start = np.full((len(ys), len(xs)), np.nan, dtype="float32")
    storage_end = np.full((len(ys), len(xs)), np.nan, dtype="float32")
    for cid in daily:
        cid_grid[y_of[cid], x_of[cid]] = cid
        initial, final = storage[cid]
        storage_start[y_of[cid], x_of[cid]] = initial
        storage_end[y_of[cid], x_of[cid]] = final
    ds = ds.assign_coords(cid=(("y", "x"), cid_grid))
    ds["storage_start"] = (("y", "x"), storage_start)
    ds["storage_end"] = (("y", "x"), storage_end)
    for var in ds.data_vars:
        ds[var].attrs["units"] = "cm" if var.startswith("storage") else "mm/day"
    ds.attrs["crs"] = grid.attrs.get("crs")
    ds.attrs["transform"] = grid.attrs.get("transform")
    ds.attrs["workdir"] = str(Path(workdir).resolve())
    return ds


def read_daily_out(path: str | Path) -> dict[str, np.ndarray]:
    """Read the daily blocks of a HELP .OUT file.

    Returns arrays of the same length: years, days (julian), rain, runoff, et, ezone,
    head_first, drain (the sum of the DRAIN column of every draining subprofile),
    leak_first and leak_last, the fluxes in mm/day.
    """
    with Path(path).open() as csvfile:
        csvread = list(csv.reader(csvfile))

    out = {
        key: []
        for key in (
            "years",
            "days",
            "rain",
            "runoff",
            "et",
            "ezone",
            "head_first",
            "drain",
            "leak_first",
            "leak_last",
        )
    }
    year = None
    for line in csvread:
        if not line:
            continue
        line = line[0]
        if "DAILY OUTPUT FOR YEAR" in line:
            year = int(line.split()[-1])
            days_in_year = 366 if calendar.isleap(year) else 365
        elif year is not None:
            try:
                day = int(line[2:5])
                values = (
                    float(line[13:19]),
                    float(line[19:26]),
                    float(line[26:33]),
                    float(line[33:41]),
                )
                # After the evaporative zone, one HEAD, DRAIN, LEAK block of three
                # columns per draining subprofile; the drainage is their sum.
                tail = line[41:].split()
                head_first = float(tail[0])
                drain = sum(float(v) for v in tail[1::3])
                leak_first = float(tail[2])
                leak_last = float(tail[-1])
            except (ValueError, IndexError):
                continue
            out["years"].append(year)
            out["days"].append(day)
            for key, value in zip(
                ("rain", "runoff", "et", "ezone", "head_first", "drain", "leak_first", "leak_last"),
                (*values, head_first, drain, leak_first, leak_last),
                strict=True,
            ):
                out[key].append(value)
            if day == days_in_year:
                year = None
    return {
        "years": np.array(out["years"]).astype("uint16"),
        "days": np.array(out["days"]).astype("uint16"),
        "rain": np.array(out["rain"]).astype("float32"),
        "runoff": np.array(out["runoff"]).astype("float32"),
        "et": np.array(out["et"]).astype("float32"),
        "ezone": np.array(out["ezone"]).astype("float32"),
        "head_first": np.array(out["head_first"]).astype("float32"),
        "drain": np.array(out["drain"]).astype("float32"),
        "leak_first": np.array(out["leak_first"]).astype("float32"),
        "leak_last": np.array(out["leak_last"]).astype("float32"),
    }


def read_monthly_out(path: str | Path) -> dict[str, np.ndarray]:
    """Read the monthly blocks of a HELP .OUT file.

    Returns years (nyear,) and precip, runoff, evapo, subrun1, subrun2, perco and rechg
    as (nyear, 12) float32 arrays in mm/month. subrun1 and subrun2 are the lateral
    drainage of the first and of every other draining subprofile, rechg the percolation
    below the last layer.
    """
    with Path(path).open() as csvfile:
        csvread = list(csv.reader(csvfile))

    arr_years = []
    blocks = []
    year = None
    i = 0
    while i + 1 < len(csvread):
        if not csvread[i]:
            i += 1
            continue
        line = csvread[i][0]
        if "MONTHLY TOTALS" in line:
            year = int(line.split()[-1])
            arr_years.append(year)
            subrun1 = None
            subrun2 = np.zeros(12).astype("float32")
            percol = None
            while True:
                i += 1
                if i >= len(csvread):
                    break
                if not csvread[i]:
                    continue
                line = csvread[i][0]
                if "**********" in line:
                    break
                elif "PRECIPITATION" in line:
                    precip = np.array(line.split()[-12:]).astype("float32")
                elif "RUNOFF" in line:
                    runoff = np.array(line.split()[-12:]).astype("float32")
                elif "EVAPOTRANSPIRATION" in line:
                    evapo = np.array(line.split()[-12:]).astype("float32")
                elif "LAT. DRAINAGE" in line:
                    if subrun1 is None:
                        subrun1 = np.array(line.split()[-12:]).astype("float32")
                    else:
                        subrun2 += np.array(line.split()[-12:]).astype("float32")
                elif "PERCOLATION" in line:
                    if percol is None:
                        percol = np.array(line.split()[-12:]).astype("float32")
                    rechg = np.array(line.split()[-12:]).astype("float32")
            blocks.append(
                {
                    "precip": precip,
                    "runoff": runoff,
                    "evapo": np.array(evapo).astype("float32"),
                    "subrun1": np.zeros(12).astype("float32") if subrun1 is None else subrun1,
                    "subrun2": subrun2,
                    "perco": np.array(percol).astype("float32"),
                    "rechg": np.array(rechg).astype("float32"),
                }
            )
        elif "FINAL WATER STORAGE" in line:
            break
        i += 1

    data = {"years": np.array(arr_years).astype("uint16")}
    for key in ("precip", "runoff", "evapo", "subrun1", "subrun2", "perco", "rechg"):
        data[key] = np.vstack([block[key] for block in blocks])
    return data


def read_storage_out(path: str | Path) -> tuple[float, float]:
    """The water storage of a HELP .OUT file, at the start and at the end, in cm.

    The initial storage is the sum over the layers of the initial soil water content
    times the thickness, read from the layer description; the final one is the sum of
    the per-layer storage and the snow water of the final block. Their difference is
    the change of storage of the water balance.
    """
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    contents = re.findall(r"INITIAL SOIL WATER CONTENT\s+=\s+([\d.]+)", text)
    thicknesses = re.findall(r"THICKNESS\s+=\s+([\d.]+)\s+CM", text)
    if len(contents) != len(thicknesses):
        raise DataError(
            f"{Path(path).name} holds {len(contents)} initial water contents and "
            f"{len(thicknesses)} layer thicknesses: the output is truncated",
            code="E202",
        )
    initial = sum(float(sw) * float(th) for sw, th in zip(contents, thicknesses, strict=True))
    tail = text[text.index("FINAL WATER STORAGE") :]
    final = sum(float(cm) for cm in re.findall(r"^\s+\d+\s+([\d.]+)\s+[\d.]+\s*$", tail, re.M))
    final += float(re.search(r"SNOW WATER\s+([\d.]+)", tail).group(1))
    return initial, final
