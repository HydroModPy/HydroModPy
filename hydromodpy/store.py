"""The port a solver writes its results through, and the in-memory store.

A solver never reads `runs/`. Its `read(sim, store, keep)` writes fields by their name in
`FIELDS`, the time axis with interval bounds and steady flags, the float64 final state,
and the Parquet tables of `TABLES`. Two stores meet the port: the run folder
(`runs/zarr_store.py`, Zarr 3 and Parquet) and `MemoryStore`, for tests and scripts.

A time-varying float field is kept in compact precision: float32 whose mantissa is rounded
to nearest, ties to even, at 16 explicit bits (CF-1.11 bitround). Rounding is performed
once from float64 so the float32 cast is exact. `FORMAT = 1` is the single format integer
shared by the run folder, Zarr roots, and Parquet footers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Protocol

import numpy as np

from hydromodpy.errors import ResultsError, UnknownFieldError
from hydromodpy.fields import FIELDS, solute_slug
from hydromodpy.options import Numbers, dev, expert

FORMAT = 1
"""Single format version integer written in the outcome, Zarr roots, and Parquet footers."""

SENTINEL = 1e20
"""A value beyond this magnitude is a solver no-data (HDRY, HNOFLO) and becomes NaN."""

Precision = Literal["compact", "exact"]


class StorageOptions(Numbers):
    """[run.storage] how the results take their place on disk."""

    mantissa_bits: int = expert(
        16,
        ge=1,
        le=23,
        unit="bits",
        description="Bits a compact value keeps out of the 23 of a float32. 16 bits keep a head of "
        "100 m to about 1 mm. Fewer bits make smaller files and coarser numbers.",
    )
    compression_level: int = dev(
        5,
        ge=1,
        le=9,
        description="Effort of the zstd compression of fields and tables. It changes the size of the "
        "files and the time to write them, never a value.",
    )
    chunk_bytes: int = dev(
        1_048_576,
        ge=4096,
        unit="bytes",
        description="Size of one block of a field that varies in time. A map is read faster with "
        "large blocks, the series of one cell with small ones.",
    )


_FLOAT32_MAX = float(np.finfo(np.float32).max)


def round_mantissa(values, kept_bits: int = 16) -> np.ndarray:
    """`values` as float32 rounded to nearest, ties to even, at `kept_bits` mantissa bits."""
    if not 1 <= int(kept_bits) <= 23:
        raise ValueError(f"kept_bits must lie in 1..23, got {kept_bits}")
    source = np.array(values, dtype=np.float64)
    nan = np.isnan(source)
    finite = np.isfinite(source)
    beyond = finite & (np.abs(source) > _FLOAT32_MAX)
    if beyond.any():
        raise ValueError(f"{int(beyond.sum())} finite values exceed the float32 range")
    drop = 52 - int(kept_bits)
    bits = source.view(np.uint64)
    lowest_kept = np.bitwise_and(np.right_shift(bits, np.uint64(drop)), np.uint64(1))
    bits += np.uint64((1 << (drop - 1)) - 1)
    bits += lowest_kept
    np.bitwise_and(bits, np.uint64(~((1 << drop) - 1) & 0xFFFF_FFFF_FFFF_FFFF), out=bits)
    with np.errstate(over="ignore"):
        rounded = source.astype(np.float32)
    overflow = finite & np.isinf(rounded)
    if overflow.any():
        largest = np.float32((2.0 - 2.0 ** -int(kept_bits)) * 2.0**127)
        rounded[overflow] = np.copysign(largest, source[overflow])
    rounded[nan] = np.float32(np.nan)
    return rounded


def mask_sentinels(values) -> np.ndarray:
    """Solver no-data values (|v| > 1e20) become NaN. Non-float arrays come back as given."""
    a = np.asarray(values)
    if a.dtype.kind != "f":
        return a
    out = np.array(a, dtype=np.float64)
    out[np.abs(out) > SENTINEL] = np.nan
    return out


def stored(values, precision: Precision = "compact", kept_bits: int = 16) -> np.ndarray:
    """A time-varying field as a store keeps it: sentinels masked, then rounded."""
    a = mask_sentinels(values)
    if a.dtype.kind != "f" or precision == "exact":
        return a
    return round_mantissa(a, kept_bits)


@dataclass(frozen=True)
class Table:
    """One Parquet table of the run: columns `(name, arrow_type, unit)` in order, and primary key."""

    columns: tuple[tuple[str, str, str], ...]
    pk: tuple[str, ...]


def table_columns(name: str) -> list[str]:
    """Column names of a table of `TABLES`, in their stored order."""
    return [c for c, _, _ in TABLES[name].columns]


def table_units(name: str) -> dict[str, str]:
    """Column name -> unit string of a table of `TABLES`."""
    return {c: u for c, _, u in TABLES[name].columns}


def check_field(name: str) -> None:
    """Refuse a field that FIELDS does not hold (E901)."""
    if name not in FIELDS:
        raise UnknownFieldError(name, FIELDS)


def check_table(name: str, frame) -> None:
    """Refuse a table that TABLES does not hold, or a frame with an unknown column (E901)."""
    if name not in TABLES:
        raise ResultsError(f"the table {name!r} is not in TABLES of store.py", code="E901")
    unknown = [c for c in frame.columns if c not in table_columns(name)]
    if unknown:
        raise ResultsError(
            f"table {name} has no columns {unknown}, add them to TABLES first", code="E901"
        )


def conform(name: str, frame, run_id: str | None = None):
    """The rows in the column order of the table, absent columns null, `run_id` set."""
    import pandas as pd

    check_table(name, frame)
    out = frame.copy()
    for column in table_columns(name):
        if column not in out.columns:
            out[column] = None
    if "run_id" in out.columns and run_id is not None:
        out["run_id"] = run_id
    for column, kind, _ in TABLES[name].columns:
        if kind.startswith("timestamp") and out[column].notna().any():
            out[column] = pd.to_datetime(out[column], utc=True).dt.floor("ms")
    return out[table_columns(name)].reset_index(drop=True)


def arrow_schema(name: str):
    """The pyarrow schema of a table of TABLES, with each column's unit in its metadata."""
    import pyarrow as pa

    def arrow(kind: str):
        if kind.startswith("timestamp"):
            return pa.timestamp("ms", tz="UTC")
        return {
            "string": pa.string(),
            "int32": pa.int32(),
            "int64": pa.int64(),
            "double": pa.float64(),
            "bool": pa.bool_(),
            "date32": pa.date32(),
            "list<int32>": pa.list_(pa.int32()),
        }[kind]

    return pa.schema(
        [pa.field(c, arrow(k), metadata={"unit": u}) for c, k, u in TABLES[name].columns]
    )


class Store(Protocol):
    """What a solver writes its results through. Two implementations: folder and memory."""

    def write_time(
        self,
        ends_epoch_s: np.ndarray,
        bounds_epoch_s: np.ndarray | None = None,
        steady: np.ndarray | None = None,
        dated: bool = True,
    ) -> None:
        """The exclusive end of each saved interval, int64 seconds since 1970-01-01 UTC."""

    def write_field(
        self,
        name: str,
        values: np.ndarray,
        start: int = 0,
        species: str | None = None,
        transport: str | None = None,
    ) -> None:
        """A field of FIELDS. A time-varying one is written from time index `start`.

        `species` names the solute of a concentration, stored as `concentration_<slug>`.
        """

    def write_array(
        self,
        path: str,
        values: np.ndarray,
        dimension_names: tuple[str, ...] = (),
        attrs: dict[str, object] | None = None,
    ) -> None:
        """A static array outside FIELDS, such as UGRID topology or terrain rasters."""

    def write_state(
        self,
        name: str,
        values: np.ndarray,
        attrs: dict[str, object] | None = None,
        dimension_names: tuple[str, ...] = (),
    ) -> None:
        """An array of `final_state.zarr`, kept in float64 (or string ids) to restart a run."""

    def write_table(self, name: str, frame) -> None:
        """Rows of a table of TABLES, without the `run_id` column (the store adds it)."""


@dataclass
class MemoryStore:
    """A store that keeps everything in dicts, for tests and scripts."""

    precision: Precision = "compact"
    time: np.ndarray | None = None
    time_bounds: np.ndarray | None = None
    period_steady: np.ndarray | None = None
    dated: bool = True
    fields: dict[str, np.ndarray] = field(default_factory=dict)
    attrs: dict[str, dict[str, object]] = field(default_factory=dict)
    state: dict[str, np.ndarray] = field(default_factory=dict)
    tables: dict[str, object] = field(default_factory=dict)

    def write_time(
        self,
        ends_epoch_s: np.ndarray,
        bounds_epoch_s: np.ndarray | None = None,
        steady: np.ndarray | None = None,
        dated: bool = True,
    ) -> None:
        self.time = np.asarray(ends_epoch_s, dtype=np.int64)
        self.time_bounds = (
            None if bounds_epoch_s is None else np.asarray(bounds_epoch_s, dtype=np.int64)
        )
        self.period_steady = None if steady is None else np.asarray(steady, dtype=np.int8)
        self.dated = bool(dated)

    def write_field(
        self,
        name: str,
        values: np.ndarray,
        start: int = 0,
        species: str | None = None,
        transport: str | None = None,
    ) -> None:
        check_field(name)
        values = np.asarray(values)
        timed = FIELDS[name].shape.startswith("time")
        key = name if species is None else f"{name}_{solute_slug(species)}"
        meta: dict[str, object] = {}
        if species is not None:
            meta["solute"] = str(species)
        if transport is not None:
            meta["transport"] = str(transport)
        if meta:
            self.attrs[key] = meta
        if not timed:
            self.fields[key] = mask_sentinels(values)
            return
        values = stored(values, self.precision)
        if self.time is None:
            raise ValueError(f"write_time before the time-varying field {name}")
        full = self.fields.get(key)
        if full is None:
            full = np.full((self.time.size, *values.shape[1:]), np.nan, dtype=values.dtype)
            self.fields[key] = full
        full[start : start + values.shape[0]] = values

    def write_array(
        self,
        path: str,
        values: np.ndarray,
        dimension_names: tuple[str, ...] = (),
        attrs: dict[str, object] | None = None,
    ) -> None:
        del dimension_names
        self.fields[path] = np.array(values)
        if attrs:
            self.attrs[path] = dict(attrs)

    def write_state(
        self,
        name: str,
        values: np.ndarray,
        attrs: dict[str, object] | None = None,
        dimension_names: tuple[str, ...] = (),
    ) -> None:
        del attrs, dimension_names
        arr = np.asarray(values)
        if arr.dtype.kind in "UST":
            self.state[name] = arr.astype(str)
        else:
            self.state[name] = mask_sentinels(np.asarray(arr, dtype=np.float64))

    def write_table(self, name: str, frame) -> None:
        import pandas as pd

        frame = conform(name, frame)
        old = self.tables.get(name)
        self.tables[name] = frame if old is None else pd.concat([old, frame], ignore_index=True)


TABLES = {
    "stream_reaches": Table(
        columns=(
            ("run_id", "string", "none"),
            ("reach_id", "string", "none"),
            ("network_id", "string", "none"),
            ("reach", "int32", "1"),
            ("face", "int32", "1"),
            ("layer", "int32", "1"),
            ("bed_top", "double", "m"),
            ("bed_thickness", "double", "m"),
            ("length", "double", "m"),
            ("width", "double", "m"),
            ("slope", "double", "1"),
            ("bed_conductivity", "double", "m s-1"),
            ("manning", "double", "s m-1/3"),
            ("upstream_fraction", "double", "1"),
            ("strahler", "int32", "1"),
            ("downstream", "list<int32>", "1"),
        ),
        pk=("run_id", "reach_id"),
    ),
    "budgets": Table(
        columns=(
            ("run_id", "string", "none"),
            ("timestep", "int64", "1"),
            ("zone_id", "string", "none"),
            ("term", "string", "none"),
            ("flux_in", "double", "m3 s-1"),
            ("flux_out", "double", "m3 s-1"),
            ("unit", "string", "none"),
        ),
        pk=("run_id", "timestep", "zone_id", "term"),
    ),
    "mass_balance": Table(
        columns=(
            ("run_id", "string", "none"),
            ("timestep", "int64", "1"),
            ("quantity", "string", "none"),
            ("total_in", "double", "see column unit"),
            ("total_out", "double", "see column unit"),
            ("storage_in", "double", "see column unit"),
            ("storage_out", "double", "see column unit"),
            ("percent_error", "double", "%"),
            ("unit", "string", "none"),
        ),
        pk=("run_id", "timestep", "quantity"),
    ),
    "timeseries": Table(
        columns=(
            ("run_id", "string", "none"),
            ("station_id", "string", "none"),
            ("variable", "string", "none"),
            ("source", "string", "none"),
            ("component", "string", "none"),
            ("timestep", "int64", "1"),
            ("time", "timestamp[ms, tz=UTC]", "ms since 1970-01-01T00:00:00Z"),
            ("value", "double", "see column unit"),
            ("unit", "string", "none"),
        ),
        pk=("run_id", "station_id", "variable", "source", "timestep"),
    ),
    "metrics": Table(
        columns=(
            ("run_id", "string", "none"),
            ("station_id", "string", "none"),
            ("variable", "string", "none"),
            ("metric", "string", "none"),
            ("value", "double", "1"),
            ("window_name", "string", "none"),
            ("window_role", "string", "none"),
            ("window_start", "date32", "days since 1970-01-01"),
            ("window_end", "date32", "days since 1970-01-01"),
            ("n_samples", "int64", "1"),
            ("n_clipped", "int64", "1"),
            ("n_sim_nan", "int64", "1"),
            ("metric_rule_version", "string", "none"),
            ("valid_from", "timestamp[ms, tz=UTC]", "ms since 1970-01-01T00:00:00Z"),
        ),
        pk=("run_id", "station_id", "variable", "metric", "window_name"),
    ),
    "checks": Table(
        columns=(
            ("run_id", "string", "none"),
            ("solver", "string", "none"),
            ("name", "string", "none"),
            ("value", "double", "see column unit"),
            ("unit", "string", "none"),
        ),
        pk=("run_id", "solver", "name"),
    ),
    "parameters": Table(
        columns=(
            ("run_id", "string", "none"),
            ("param_name", "string", "none"),
            ("zone_id", "string", "none"),
            ("value", "double", "see column unit"),
            ("unit", "string", "none"),
            ("parameterization", "string", "none"),
            ("valid_from", "timestamp[ms, tz=UTC]", "ms since 1970-01-01T00:00:00Z"),
            ("origin", "string", "none"),
            ("calibrated", "bool", "1"),
        ),
        pk=("run_id", "param_name", "zone_id"),
    ),
    "line_edges": Table(
        columns=(
            ("run_id", "string", "none"),
            ("face_row", "int32", "1"),
            ("family", "string", "none"),
            ("edge_id", "int32", "1"),
            ("node_a", "int32", "1"),
            ("node_b", "int32", "1"),
            ("cell_a", "int32", "1"),
            ("cell_b", "int32", "1"),
            ("zone_left", "string", "none"),
            ("zone_right", "string", "none"),
        ),
        pk=("run_id", "face_row"),
    ),
    "line_cells": Table(
        columns=(
            ("run_id", "string", "none"),
            ("family", "string", "none"),
            ("chain_id", "int32", "1"),
            ("position", "int32", "1"),
            ("cell_id", "int32", "1"),
            ("offset_m", "double", "m"),
        ),
        pk=("run_id", "family", "chain_id", "position"),
    ),
    "particle_tracks": Table(
        columns=(
            ("run_id", "string", "none"),
            ("transport", "string", "none"),
            ("particle", "int64", "1"),
            ("step", "int32", "1"),
            ("time", "double", "s"),
            ("x", "double", "m"),
            ("y", "double", "m"),
            ("z", "double", "m"),
            ("status", "int32", "1"),
            ("reason", "int32", "1"),
        ),
        pk=("run_id", "transport", "particle", "step"),
    ),
    "stations": Table(
        columns=(
            ("run_id", "string", "none"),
            ("station_id", "string", "none"),
            ("kind", "string", "none"),
            ("name", "string", "none"),
            ("x", "double", "m"),
            ("y", "double", "m"),
            ("layer", "int32", "1"),
            ("face", "int32", "1"),
        ),
        pk=("run_id", "station_id"),
    ),
    "records": Table(
        columns=(
            ("run_id", "string", "none"),
            ("variable", "string", "none"),
            ("station_id", "string", "none"),
            ("time", "timestamp[ms, tz=UTC]", "ms since 1970-01-01T00:00:00Z"),
            ("value", "double", "see column unit"),
            ("unit", "string", "none"),
            ("source", "string", "none"),
            ("x", "double", "m"),
            ("y", "double", "m"),
        ),
        pk=("run_id", "variable", "station_id", "time"),
    ),
}
"""The Parquet tables of a run, format 1. Every table name and column unit is written here only."""
