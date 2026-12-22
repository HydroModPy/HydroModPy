"""The port a solver writes its results through, and the in-memory store.

A solver never reads `runs/`. Its `read(sim, store, keep)` writes fields by their name in
`FIELDS`, the time axis, the final state and the tables of `TABLES`. Two stores meet the
port: the folder of a run (`runs/zarr_store.py`, Zarr and Parquet) and `MemoryStore`, for
tests and scripts.

A time-varying float field is kept in the compact precision: float32 whose mantissa is
rounded to nearest, ties to even, at 16 explicit bits (CF-1.11 bitround). The rounding is
done once, from float64, so the float32 cast that follows is exact.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Protocol

import numpy as np

from hydromodpy.errors import ResultsError, UnknownFieldError
from hydromodpy.fields import FIELDS

KEPT_MANTISSA_BITS = 16
"""Explicit mantissa bits a compact value keeps, out of the 23 of a float32."""

SENTINEL = 1e20
"""A value beyond this magnitude is a solver no-data (HDRY, HNOFLO) and becomes NaN."""

SCHEMA_VERSION = "v3"
"""Version of the Parquet table schemas, in the `hmp.schema_version` footer."""

Precision = Literal["compact", "exact"]

_FLOAT32_MAX = float(np.finfo(np.float32).max)


def round_mantissa(values, kept_bits: int = KEPT_MANTISSA_BITS) -> np.ndarray:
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
    """Solver no-data values (|v| > 1e20) become NaN. Integer arrays come back as given."""
    a = np.asarray(values)
    if a.dtype.kind != "f":
        return a
    out = np.array(a, dtype=np.float64)
    out[np.abs(out) > SENTINEL] = np.nan
    return out


def stored(values, precision: Precision = "compact") -> np.ndarray:
    """A time-varying field as a store keeps it: sentinels masked, then rounded."""
    a = mask_sentinels(values)
    if a.dtype.kind != "f" or precision == "exact":
        return a
    return round_mantissa(a)


@dataclass(frozen=True)
class Table:
    """One Parquet table of the run: its columns in order with their Arrow type, and its key."""

    columns: tuple[tuple[str, str], ...]
    pk: tuple[str, ...]


def table_columns(name: str) -> list[str]:
    """Column names of a table of `TABLES`, in their stored order."""
    return [c for c, _ in TABLES[name].columns]


def check_field(name: str) -> None:
    """Refuse a field that FIELDS does not hold (E901)."""
    if name not in FIELDS:
        raise UnknownFieldError(name, FIELDS)


def check_table(name: str, frame) -> None:
    """Refuse a table that TABLES does not hold, or a frame with a column it does not know (E901)."""
    if name not in TABLES:
        raise ResultsError(f"the table {name!r} is not in TABLES of store.py", code="E901")
    unknown = [c for c in frame.columns if c not in table_columns(name)]
    if unknown:
        raise ResultsError(
            f"table {name} has no columns {unknown}, add them to TABLES first", code="E901"
        )


def conform(name: str, frame, sim_id: str | None = None):
    """The rows in the column order of the table, absent columns null, sim_id set."""
    import pandas as pd

    check_table(name, frame)
    out = frame.copy()
    for column in table_columns(name):
        if column not in out.columns:
            out[column] = None
    if "sim_id" in out.columns and sim_id is not None:
        out["sim_id"] = sim_id
    for column, kind in TABLES[name].columns:
        if kind.startswith("timestamp") and out[column].notna().any():
            out[column] = pd.to_datetime(out[column], utc=True).dt.floor("ms")
    return out[table_columns(name)].reset_index(drop=True)


def arrow_schema(name: str):
    """The pyarrow schema of a table of TABLES."""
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

    return pa.schema([(c, arrow(k)) for c, k in TABLES[name].columns])


class Store(Protocol):
    """What a solver writes its results through. Two implementations: folder and memory."""

    def write_time(self, ends_epoch_s: np.ndarray) -> None:
        """The exclusive end of each saved period, int64 seconds since 1970-01-01 UTC."""

    def write_field(
        self, name: str, values: np.ndarray, start: int = 0, species: str | None = None
    ) -> None:
        """A field of FIELDS. A time-varying one is written from time index `start`.

        `species` names the solute of a concentration, stored under `concentration/<species>`.
        """

    def write_array(
        self,
        path: str,
        values: np.ndarray,
        dimension_names: tuple[str, ...] = (),
        attrs: dict[str, object] | None = None,
    ) -> None:
        """A static array that is not in FIELDS, such as the layer interfaces of the mesh."""

    def write_state(self, name: str, values: np.ndarray, attrs: dict | None = None) -> None:
        """An array of the final state, kept in float64 to restart a run."""

    def write_table(self, name: str, frame) -> None:
        """Rows of a table of TABLES, without the sim_id column (the store adds it)."""


@dataclass
class MemoryStore:
    """A store that keeps everything in dicts, for tests and scripts."""

    precision: Precision = "compact"
    time: np.ndarray | None = None
    fields: dict[str, np.ndarray] = field(default_factory=dict)
    state: dict[str, np.ndarray] = field(default_factory=dict)
    tables: dict[str, object] = field(default_factory=dict)

    def write_time(self, ends_epoch_s: np.ndarray) -> None:
        self.time = np.asarray(ends_epoch_s, dtype=np.int64)

    def write_field(
        self, name: str, values: np.ndarray, start: int = 0, species: str | None = None
    ) -> None:
        check_field(name)
        values = np.asarray(values)
        timed = FIELDS[name].shape.startswith("time")
        if species is not None:
            name = f"{name}/{species}"
        if not timed:
            self.fields[name] = mask_sentinels(values)
            return
        values = stored(values, self.precision)
        if self.time is None:
            raise ValueError(f"write_time before the time-varying field {name}")
        full = self.fields.get(name)
        if full is None:
            full = np.full((self.time.size, *values.shape[1:]), np.nan, dtype=values.dtype)
            self.fields[name] = full
        full[start : start + values.shape[0]] = values

    def write_array(
        self,
        path: str,
        values: np.ndarray,
        dimension_names: tuple[str, ...] = (),
        attrs: dict[str, object] | None = None,
    ) -> None:
        self.fields[path] = np.array(values)

    def write_state(self, name: str, values: np.ndarray, attrs: dict | None = None) -> None:
        self.state[name] = mask_sentinels(np.asarray(values, dtype=np.float64))

    def write_table(self, name: str, frame) -> None:
        import pandas as pd

        frame = conform(name, frame)
        old = self.tables.get(name)
        self.tables[name] = frame if old is None else pd.concat([old, frame], ignore_index=True)


TABLES = {
    "sfr_reaches": Table(
        columns=(
            ("sim_id", "string"),
            ("reach_id", "string"),
            ("network_id", "string"),
            ("reach", "int32"),
            ("cell2d", "int32"),
            ("layer", "int32"),
            ("rtp", "double"),
            ("rbth", "double"),
            ("rlen", "double"),
            ("rwid", "double"),
            ("rgrd", "double"),
            ("rhk", "double"),
            ("manning", "double"),
            ("ustrf", "double"),
            ("strahler", "int32"),
            ("downstream", "list<int32>"),
        ),
        pk=("sim_id", "reach_id"),
    ),
    "budgets": Table(
        columns=(
            ("sim_id", "string"),
            ("timestep", "int64"),
            ("zone_id", "string"),
            ("component", "string"),
            ("flux_in", "double"),
            ("flux_out", "double"),
            ("unit", "string"),
        ),
        pk=("sim_id", "timestep", "zone_id", "component"),
    ),
    "mass_balance": Table(
        columns=(
            ("sim_id", "string"),
            ("timestep", "int64"),
            ("quantity", "string"),
            ("total_in", "double"),
            ("total_out", "double"),
            ("storage_in", "double"),
            ("storage_out", "double"),
            ("percent_error", "double"),
            ("unit", "string"),
        ),
        pk=("sim_id", "timestep", "quantity"),
    ),
    "timeseries": Table(
        columns=(
            ("sim_id", "string"),
            ("station_id", "string"),
            ("variable", "string"),
            ("source", "string"),
            ("component", "string"),
            ("timestep", "int64"),
            ("time", "timestamp[ms, tz=UTC]"),
            ("value", "double"),
            ("unit", "string"),
        ),
        pk=("sim_id", "station_id", "variable", "source", "timestep"),
    ),
    "metrics": Table(
        columns=(
            ("sim_id", "string"),
            ("station_id", "string"),
            ("variable", "string"),
            ("metric", "string"),
            ("value", "double"),
            ("window_name", "string"),
            ("window_role", "string"),
            ("window_start", "date32"),
            ("window_end", "date32"),
            ("n_samples", "int64"),
            ("n_clipped", "int64"),
            ("n_sim_nan", "int64"),
            ("metric_rule_version", "string"),
            ("valid_from", "timestamp[ms, tz=UTC]"),
        ),
        pk=("sim_id", "station_id", "variable", "metric", "window_name"),
    ),
    "parameters": Table(
        columns=(
            ("sim_id", "string"),
            ("param_name", "string"),
            ("zone_id", "string"),
            ("value", "double"),
            ("unit", "string"),
            ("parameterization", "string"),
            ("valid_from", "timestamp[ms, tz=UTC]"),
            ("origin", "string"),
            ("calibrated", "bool"),
        ),
        pk=("sim_id", "param_name", "zone_id"),
    ),
    "mesh_face_families": Table(
        columns=(
            ("sim_id", "string"),
            ("face_row", "int32"),
            ("family", "string"),
            ("edge_id", "int32"),
            ("node_a", "int32"),
            ("node_b", "int32"),
            ("cell_a", "int32"),
            ("cell_b", "int32"),
            ("zone_left", "string"),
            ("zone_right", "string"),
        ),
        pk=("sim_id", "face_row"),
    ),
    "mesh_cell_families": Table(
        columns=(
            ("sim_id", "string"),
            ("family", "string"),
            ("chain_id", "int32"),
            ("position", "int32"),
            ("cell_id", "int32"),
            ("offset_m", "double"),
        ),
        pk=("sim_id", "family", "chain_id", "position"),
    ),
}
"""The Parquet tables of a run, schema version v3. A table name is written here only."""
