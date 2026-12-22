"""The store of a run folder: fields in `fields.zarr`, the final state, the Parquet tables.

It meets the `Store` port of `store.py`. `fields.zarr` follows CF-1.11 and UGRID-1.0:
the `face` and `layer` axes are written once at the root, every field of `FIELDS` at its
registered path, and the mesh, terrain and model add their arrays beside them through
`write_array`. Time-varying float fields are float32 in the compact precision, rounded to
16 kept mantissa bits. The relative rounding error is at most 2**-17 (7.6e-6), so a head
of 100 m is held within 1 mm. They are chunked by about 1 MiB and compressed by Blosc zstd
with bit shuffle. `final_state/` holds the last head as float64, so a restart reads it
exactly. A table merges its new rows over the rows on disk, last one wins on the key.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from hydromodpy.errors import ResultsError
from hydromodpy.fields import DIMENSIONS, FIELDS, cf_attributes
from hydromodpy.io import write_parquet
from hydromodpy.store import (
    KEPT_MANTISSA_BITS,
    SCHEMA_VERSION,
    TABLES,
    Precision,
    arrow_schema,
    check_field,
    conform,
    mask_sentinels,
    stored,
)

CHUNK_BYTES = 1 << 20
"""Target size of a chunk of a time-varying field."""

TIME_ATTRS = {
    "units": "seconds since 1970-01-01T00:00:00Z",
    "calendar": "proleptic_gregorian",
    "standard_name": "time",
    "long_name": "Simulation time",
    "axis": "T",
}
FACE_ATTRS = {
    "long_name": "Index of a cell along the face axis of the fields",
    "units": "1",
    "comment": "Position along the face axis of every field array, and row of mesh/face_node_connectivity.",
}
LAYER_ATTRS = {
    "long_name": "Model layer index, 0 at the top of the aquifer",
    "units": "1",
    "positive": "down",
}
QUANTIZATION_ATTRS = {
    "algorithm": "bitround",
    "implementation": "hydromodpy.store.round_mantissa: round to nearest, ties to even, from float64, then an exact cast to float32",
}
FINAL_STATE_SCHEMA = "hydromodpy.final_state.v1"


def chunks(shape: tuple[int, ...], itemsize: int) -> tuple[int, ...]:
    """Chunks of about 1 MiB: whole time steps when one fits, else a slice of cells."""
    n_t, rest = shape[0], tuple(max(1, size) for size in shape[1:])  # no face in a mesh of one cell
    per_step = int(np.prod(rest)) * itemsize
    if per_step <= CHUNK_BYTES:
        return (max(1, min(n_t, CHUNK_BYTES // max(per_step, 1))), *rest)
    inner = int(np.prod(rest[:-1])) * itemsize
    return (1, *rest[:-1], max(1, CHUNK_BYTES // inner))


def blosc():
    """The codec of a time-varying field: Blosc zstd, bit shuffle, no fixed block size."""
    from zarr.codecs import BloscCodec

    return BloscCodec(cname="zstd", clevel=5, shuffle="bitshuffle", blocksize=0)


@dataclass
class FolderStore:
    """The store of one run folder."""

    folder: Path
    sim_id: str
    n_cells: int
    n_layers: int
    precision: Precision = "compact"
    footer: dict[str, str] = field(default_factory=dict)
    defaults: dict[str, dict[str, object]] = field(default_factory=dict)
    n_time: int | None = None

    def root(self):
        """The root group of fields.zarr, created with its CF conventions and its `face`
        and `layer` axes when the file does not exist yet."""
        import zarr

        path = self.folder / "fields.zarr"
        if path.exists():
            return zarr.open_group(str(path), mode="r+")
        group = zarr.open_group(str(path), mode="w", zarr_format=3)
        group.attrs.update(
            {
                "Conventions": "CF-1.11, ACDD-1.3, UGRID-1.0",
                "n_cells": self.n_cells,
                "n_layers": self.n_layers,
            }
        )
        face = group.create_array(
            "face", shape=(self.n_cells,), dtype="int32", dimension_names=["face"]
        )
        face[:] = np.arange(self.n_cells, dtype=np.int32)
        face.attrs.update(FACE_ATTRS)
        layer = group.create_array(
            "layer", shape=(self.n_layers,), dtype="int32", dimension_names=["layer"]
        )
        layer[:] = np.arange(self.n_layers, dtype=np.int32)
        layer.attrs.update(LAYER_ATTRS)
        return group

    def write_time(self, ends_epoch_s: np.ndarray) -> None:
        """Write the `time` axis: the end of each period, in seconds since the epoch."""
        values = np.asarray(ends_epoch_s, dtype=np.int64)
        group = self.root()
        if "time" in group:
            del group["time"]
        time = group.create_array(
            "time", shape=values.shape, dtype="int64", dimension_names=["time"]
        )
        time[:] = values
        time.attrs.update(TIME_ATTRS)
        group.attrs["time_epoch"] = "1970-01-01T00:00:00Z"
        self.n_time = int(values.size)

    def write_field(
        self, name: str, values: np.ndarray, start: int = 0, species: str | None = None
    ) -> None:
        """Write a field of `FIELDS` at its registered path.

        A time-varying field is rounded to the store precision and written from the
        `start` period on; a static field is written whole, with its sentinels masked.
        The time axis is written first. `species` names the solute of a concentration, stored
        under `concentration/<species>`.
        """
        check_field(name)
        f = FIELDS[name]
        path = f.path if species is None else f"{f.path}/{species}"
        group = self.root()
        timed = f.shape.startswith("time")
        data = stored(values, self.precision) if timed else mask_sentinels(values)
        if timed and self.n_time is None:
            raise ValueError(f"write_time before the time-varying field {name}")
        if path not in group:
            shape = (self.n_time, *data.shape[1:]) if timed else data.shape
            rounded = timed and data.dtype == np.float32 and self.precision == "compact"
            kw = (
                {"compressors": [blosc()], "chunks": chunks(shape, data.dtype.itemsize)}
                if timed
                else {}
            )
            array = group.create_array(
                path,
                shape=shape,
                dtype=data.dtype,
                fill_value=np.nan if data.dtype.kind == "f" else 0,
                dimension_names=list(DIMENSIONS[f.shape]),
                **kw,
            )
            attrs = cf_attributes(name)
            if rounded:
                attrs |= {
                    "quantization": "quantization_info",
                    "quantization_nsb": KEPT_MANTISSA_BITS,
                }
                if "quantization_info" not in group:
                    info = group.create_array("quantization_info", shape=(), dtype="int32")
                    info.attrs.update(QUANTIZATION_ATTRS)
            array.attrs.update(attrs)
        array = group[path]
        if timed:
            array[start : start + data.shape[0]] = data
        else:
            array[...] = data

    def write_array(
        self,
        path: str,
        values: np.ndarray,
        dimension_names: tuple[str, ...] = (),
        attrs: dict[str, object] | None = None,
        fill_value: object = None,
        compressors=None,
    ) -> None:
        """Write one static array at `path` of fields.zarr, creating its parent groups.

        For the arrays the mesh, the terrain and the model add beside the fields of
        `FIELDS` (UGRID topology, a raster on its own x/y grid, the descent masks):
        `path` is the Zarr path, `dimension_names` its CF axes, `attrs` its attributes.
        A float array fills with 0.0 unless `fill_value` says otherwise.
        """
        group = self.root()
        *parents, name = path.split("/")
        for part in parents:
            group = group.require_group(part)
        data = np.asarray(values)
        if name in group:
            del group[name]
        if fill_value is None:
            fill_value = 0.0 if data.dtype.kind == "f" else (False if data.dtype.kind == "b" else 0)
        array = group.create_array(
            name,
            shape=data.shape,
            dtype=data.dtype,
            dimension_names=list(dimension_names),
            fill_value=fill_value,
            compressors=compressors,
        )
        if data.size:
            array[...] = data
        array.attrs.update(attrs or {})

    def write_state(self, name: str, values: np.ndarray, attrs: dict | None = None) -> None:
        """Write one array of `final_state/` as float64, so a restart reads it exactly."""
        import zarr

        path = self.folder / "final_state"
        group = zarr.open_group(str(path), mode="a", zarr_format=3)
        group.attrs.update({"schema": FINAL_STATE_SCHEMA, **(attrs or {})})
        data = mask_sentinels(np.asarray(values, dtype=np.float64))
        if name in group:
            del group[name]
        array = group.create_array(name, shape=data.shape, dtype="float64", compressors=[blosc()])
        if data.size:
            array[...] = data

    def write_table(self, name: str, frame) -> None:
        """Write one table of `TABLES` as `tables.parquet/<name>.parquet`.

        The declared defaults fill the empty cells of the frame, the new rows merge over
        the rows on disk and the last one wins on the primary key.
        """
        import pandas as pd

        frame = frame.copy()
        for column, value in self.defaults.get(name, {}).items():
            if column in frame.columns:
                frame[column] = frame[column].where(frame[column].notna(), value)
            else:
                frame[column] = value
        frame = conform(name, frame, self.sim_id)
        path = self.folder / "tables.parquet" / f"{name}.parquet"
        pk = list(TABLES[name].pk)
        if path.exists():
            frame = pd.concat([pd.read_parquet(path), frame], ignore_index=True)
        frame = frame.drop_duplicates(pk, keep="last")
        meta = {
            "hmp.schema": name,
            "hmp.schema_version": SCHEMA_VERSION,
            "hmp.pk": ",".join(pk),
            "Conventions": "CF-1.11",
            "sim_id": self.sim_id,
            **self.footer,
        }
        import pyarrow as pa

        try:
            write_parquet(path, frame.reset_index(drop=True), meta, schema=arrow_schema(name))
        except (pa.ArrowInvalid, pa.ArrowTypeError) as error:
            raise ResultsError(
                f"table {name} does not fit its columns in TABLES ({error}), fix the frame",
                code="E901",
            ) from None
