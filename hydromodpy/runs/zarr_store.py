"""The store of a run folder: flat `fields.zarr`, `final_state.zarr`, and `tables/*.parquet`.

It meets the `Store` port of `store.py`. `fields.zarr` is one flat Zarr 3 root group
following CF-1.11, ACDD-1.3, and UGRID-1.0 so xugrid and QGIS read it directly without
HydroModPy. Terrain rasters sit under `terrain/<name>/` with their own `x`, `y`, and `crs`.
Time-varying float fields are float32 in compact precision, rounded to 16 kept mantissa
bits (relative rounding error at most 2**-17, about 1 mm on a 100 m head), chunked by
about 1 MiB and compressed with Blosc zstd bitshuffle. `final_state.zarr` holds the last
head, lake and reach stages with their ids, and solute concentrations in float64 for exact restart.
Each Parquet table lives in `tables/<name>.parquet` with per-column units in Arrow field
metadata and `FORMAT = 1` in its footer.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
from pydantic import Field as OptionField

from hydromodpy.errors import ResultsError
from hydromodpy.fields import DIMENSIONS, FIELDS, cf_attributes, solute_slug
from hydromodpy.io import write_parquet
from hydromodpy.options import Options
from hydromodpy.store import (
    FORMAT,
    TABLES,
    Precision,
    StorageOptions,
    arrow_schema,
    check_field,
    conform,
    mask_sentinels,
    stored,
)

# %% constants
TIME_ATTRS = {
    "units": "seconds since 1970-01-01T00:00:00Z",
    "calendar": "proleptic_gregorian",
    "standard_name": "time",
    "long_name": "Time at the end of each saved interval",
    "axis": "T",
}
TIME_BOUNDS_ATTRS = {
    "units": "seconds since 1970-01-01T00:00:00Z",
    "calendar": "proleptic_gregorian",
    "long_name": "Start and end of each saved time interval",
}
PERIOD_STEADY_ATTRS = {
    "long_name": "Steady-state flag for each saved instant (0 transient, 1 steady)",
    "units": "1",
    "flag_values": [0, 1],
    "flag_meanings": "transient steady",
}
FACE_ATTRS = {
    "long_name": "Zero-based index of a mesh cell along the face axis",
    "units": "1",
}
LAYER_ATTRS = {
    "long_name": "Zero-based model layer index, 0 at the top of the aquifer",
    "units": "1",
    "positive": "down",
}
QUANTIZATION_ATTRS = {
    "algorithm": "bitround",
    "implementation": (
        "hydromodpy.store.round_mantissa: round to nearest, ties to even, from float64, "
        "then exact cast to float32"
    ),
}


# %% the attributes of a study
class Study(Options):
    """[study] ACDD-1.3 discovery metadata attached to the run store."""

    title: str | None = OptionField(
        None, description="Short title of the study.", examples=["Drying of the upper Nançon"]
    )
    objective: str | None = OptionField(
        None,
        description="What the study looks for, in a few sentences.",
        examples=["Find how far the streams dry in summer."],
    )
    site: str | None = OptionField(
        None, description="Name of the place, as people write it.", examples=["Nançon at Lécousse"]
    )
    reference: str | None = OptionField(
        None,
        description="Page or paper that describes the site.",
        examples=["https://doi.org/10.5194/hess-30-5571-2026"],
    )
    keywords: list[str] = OptionField(
        default_factory=list,
        description="Words to find the run by.",
        examples=[["groundwater", "low flow"]],
    )
    creators: list[str] = OptionField(
        default_factory=list, description="Authors of the study.", examples=[["Ada Rivière"]]
    )
    contact: str | None = OptionField(
        None, description="Where to write to the authors.", examples=["name@university.org"]
    )
    license: str | None = OptionField(
        None, description="License of the results, by its name or its page.", examples=["CC-BY-4.0"]
    )
    doi: str | None = OptionField(
        None, description="DOI of the study.", examples=["10.5281/zenodo.1234567"]
    )
    attribution: str | None = OptionField(
        None,
        description="Who paid for the study, and who gave the data.",
        examples=["Records of Hub'Eau, relief of the IGN"],
    )
    input_licenses: dict[str, str] = OptionField(
        default_factory=dict,
        description="Licence of your own files, by path or pattern, for an archive that takes them "
        'in. `"*"` names all of them. The files of a public source have theirs already.',
        examples=[{"data/gauge.csv": "CC-BY-4.0"}],
    )
    attached: list[str] = OptionField(
        default_factory=list,
        description="Other files of the project folder to put in its archive, by path or pattern: "
        "a script, a README, a notebook.",
        examples=[["analysis.py", "README.md"]],
    )


def acdd_attributes(study: Study | None, run_id: str) -> dict[str, object]:
    """ACDD-1.3 global attributes built from `[study]` and the run identifier.

    Parameters
    ----------
    study : Study | None
        Description of the study, from `[study]`, None for none.
    run_id : str
        Identifier of the run.

    Returns
    -------
    dict[str, object]
        Global attributes by name.
    """
    attrs: dict[str, object] = {
        "id": run_id,
        "date_created": datetime.now(UTC).replace(microsecond=0).isoformat(),
        "history": "Created by HydroModPy",
    }
    if study is None:
        return attrs
    mapping = {
        "title": study.title,
        "summary": study.objective,
        "site_name": study.site,
        "references": study.reference,
        "keywords": ", ".join(study.keywords) or None,
        "creator_name": ", ".join(study.creators) or None,
        "creator_email": study.contact,
        "license": study.license,
        "doi": study.doi,
        "acknowledgement": study.attribution,
    }
    for key, value in mapping.items():
        if value:
            attrs[key] = value
    return attrs


def _clean_attrs(attrs: dict[str, object]) -> dict[str, object]:
    """Strip None values and convert booleans to integers so NetCDF4 export never fails.

    Parameters
    ----------
    attrs : dict[str, object]
        Attributes to write.

    Returns
    -------
    dict[str, object]
        Copy without None values and `_FillValue`, booleans turned into integers.
    """
    out: dict[str, object] = {}
    for key, value in attrs.items():
        if value is None or key == "_FillValue":
            continue
        if isinstance(value, bool):
            out[key] = int(value)
        else:
            out[key] = value
    return out


# %% the store
def chunks(shape: tuple[int, ...], itemsize: int, chunk_bytes: int) -> tuple[int, ...]:
    """Chunks of about `chunk_bytes`: whole time steps when one fits, else a slice of cells.

    Parameters
    ----------
    shape : tuple[int, ...]
        Shape of the array, time first. Set in `runs.zarr_store.FolderStore.write_field`.
    itemsize : int
        Size of one value, in bytes. Set in `runs.zarr_store.FolderStore.write_field`.
    chunk_bytes : int
        Target size of a chunk, in bytes.

    Returns
    -------
    tuple[int, ...]
        Chunk shape: whole time steps when one fits, else one step and a slice of the last axis.
    """
    n_t, rest = shape[0], tuple(max(1, size) for size in shape[1:])
    per_step = int(np.prod(rest)) * itemsize
    if per_step <= chunk_bytes:
        return (max(1, min(n_t, chunk_bytes // max(per_step, 1))), *rest)
    inner = int(np.prod(rest[:-1])) * itemsize
    return (1, *rest[:-1], max(1, chunk_bytes // inner))


def blosc(level: int):
    """The codec of a time-varying field: Blosc zstd, bit shuffle, no fixed block size.

    Parameters
    ----------
    level : int
        Compression level of zstd.

    Returns
    -------
    BloscCodec
        Codec for a time-varying field.
    """
    from zarr.codecs import BloscCodec

    return BloscCodec(cname="zstd", clevel=level, shuffle="bitshuffle", blocksize=0)


@dataclass
class FolderStore:
    """The store of one run folder.

    Parameters
    ----------
    folder : Path
        Run folder.
    run_id : str
        Identifier of the run.
    n_cells : int
        Number of cells of the mesh.
    n_layers : int
        Number of layers.
    precision : Precision, optional
        Precision of the time-varying fields, from `[run]`.
    storage : StorageOptions
        Storage settings, from `[run.storage]`.
    footer : dict[str, str], optional
        Entries added to the footer of each Parquet table.
    defaults : dict[str, dict[str, object]], optional
        Values by table and column that fill the missing ones.
    study : Study | None, optional
        Description of the study, from `[study]`.
    n_time : int | None, optional
        Number of saved intervals, None before `write_time`.
    """

    folder: Path
    run_id: str
    n_cells: int
    n_layers: int
    precision: Precision = "compact"
    storage: StorageOptions = StorageOptions()
    footer: dict[str, str] = field(default_factory=dict)
    defaults: dict[str, dict[str, object]] = field(default_factory=dict)
    study: Study | None = None
    n_time: int | None = None

    def root(self):
        """The flat root group of `fields.zarr`, created with CF/ACDD/UGRID metadata and axes.

        Returns
        -------
        zarr.Group
            Root group of `fields.zarr`, opened or created.
        """
        import zarr

        path = self.folder / "fields.zarr"
        if path.exists():
            return zarr.open_group(str(path), mode="r+")
        group = zarr.open_group(str(path), mode="w", zarr_format=3)
        group.attrs.update(
            _clean_attrs(
                {
                    "Conventions": "CF-1.11, ACDD-1.3, UGRID-1.0",
                    "format": FORMAT,
                    "n_cells": int(self.n_cells),
                    "n_layers": int(self.n_layers),
                    **acdd_attributes(self.study, self.run_id),
                }
            )
        )
        if self.n_cells == 0:  # the run stopped before its mesh, it has no axis yet
            return group
        face = group.create_array(
            "face", shape=(self.n_cells,), dtype="int32", dimension_names=["face"]
        )
        face[:] = np.arange(self.n_cells, dtype=np.int32)
        face.attrs.update(FACE_ATTRS)
        if self.n_layers == 0:  # a mesh without its layers
            return group
        layer = group.create_array(
            "layer", shape=(self.n_layers,), dtype="int32", dimension_names=["layer"]
        )
        layer[:] = np.arange(self.n_layers, dtype=np.int32)
        layer.attrs.update(LAYER_ATTRS)
        return group

    def write_time(
        self,
        ends_epoch_s: np.ndarray,
        bounds_epoch_s: np.ndarray | None = None,
        steady: np.ndarray | None = None,
        dated: bool = True,
    ) -> None:
        """Write `time` (end of each saved interval), optional `time_bounds` and `period_steady`.

        Parameters
        ----------
        ends_epoch_s : np.ndarray
            End of each saved interval, in s since 1970.
        bounds_epoch_s : np.ndarray | None, optional
            Start and end of each interval (time, 2), in s since 1970, None to write none.
        steady : np.ndarray | None, optional
            Flag per saved instant (0 transient, 1 steady), None to write none.
        dated : bool, optional
            Whether the times are real dates.

        Raises
        ------
        ValueError
            When a shape does not match the number of intervals.
        """
        values = np.asarray(ends_epoch_s, dtype=np.int64)
        group = self.root()
        for existing in ("time", "time_bounds", "period_steady"):
            if existing in group:
                del group[existing]
        time = group.create_array(
            "time", shape=values.shape, dtype="int64", dimension_names=["time"]
        )
        if values.size:
            time[:] = values
        attrs = dict(TIME_ATTRS)
        if bounds_epoch_s is not None:
            bounds = np.asarray(bounds_epoch_s, dtype=np.int64)
            if bounds.shape != (values.size, 2):
                raise ValueError(
                    f"time_bounds has shape {bounds.shape}, expected ({values.size}, 2)"
                )
            arr = group.create_array(
                "time_bounds",
                shape=bounds.shape,
                dtype="int64",
                dimension_names=["time", "two"],
            )
            if bounds.size:
                arr[:] = bounds
            arr.attrs.update(TIME_BOUNDS_ATTRS)
            attrs["bounds"] = "time_bounds"
        time.attrs.update(attrs)
        if steady is not None:
            flags = np.asarray(steady, dtype=np.int8)
            if flags.shape != values.shape:
                raise ValueError(f"period_steady has shape {flags.shape}, expected {values.shape}")
            arr = group.create_array(
                "period_steady", shape=flags.shape, dtype="int8", dimension_names=["time"]
            )
            if flags.size:
                arr[:] = flags
            arr.attrs.update(PERIOD_STEADY_ATTRS)
        group.attrs["time_epoch"] = "1970-01-01T00:00:00Z"
        group.attrs["dated"] = int(bool(dated))
        if dated and values.size:
            t_start = int(bounds_epoch_s[0, 0]) if bounds_epoch_s is not None else int(values[0])
            group.attrs["time_coverage_start"] = datetime.fromtimestamp(t_start, UTC).isoformat()
            group.attrs["time_coverage_end"] = datetime.fromtimestamp(
                int(values[-1]), UTC
            ).isoformat()
        self.n_time = int(values.size)

    def write_budget_policy(
        self, policy: str, kept_terms: tuple[str, ...] | list[str] | None = None
    ) -> None:
        """Record at the root of `fields.zarr` which budget terms were kept.

        Parameters
        ----------
        policy : str
            Budget policy of the run.
        kept_terms : tuple[str, ...] | list[str] | None, optional
            Budget terms that were kept, None to write none.
        """
        group = self.root()
        group.attrs["budget_policy"] = str(policy)
        if kept_terms is not None:
            group.attrs["kept_terms"] = list(kept_terms)

    def write_field(
        self,
        name: str,
        values: np.ndarray,
        start: int = 0,
        species: str | None = None,
        transport: str | None = None,
    ) -> None:
        """Write a field of `FIELDS` at its flat root name (`concentration_<slug>` with species).

        Time-varying fields are rounded to the store precision and written from time index
        `start`; static fields are written whole with sentinels masked.

        Parameters
        ----------
        name : str
            Name of a field in `FIELDS`.
        values : np.ndarray
            Values of the field, time first for a time-varying one.
        start : int, optional
            First time index written.
        species : str | None, optional
            Solute of a concentration, None for another field.
        transport : str | None, optional
            Name of the transport, None for another field.

        Raises
        ------
        ValueError
            When a time-varying field is written before `write_time`.
        """
        check_field(name)
        f = FIELDS[name]
        key = name if species is None else f"{name}_{solute_slug(species)}"
        group = self.root()
        timed = f.shape.startswith("time")
        data = (
            stored(values, self.precision, self.storage.mantissa_bits)
            if timed
            else mask_sentinels(values)
        )
        if timed and self.n_time is None:
            raise ValueError(f"write_time before the time-varying field {name}")
        if key not in group:
            shape = (self.n_time, *data.shape[1:]) if timed else data.shape
            rounded = timed and data.dtype == np.float32 and self.precision == "compact"
            kw = (
                {
                    "compressors": [blosc(self.storage.compression_level)],
                    "chunks": chunks(shape, data.dtype.itemsize, self.storage.chunk_bytes),
                }
                if timed
                else {}
            )
            fill = -128 if name == "cell_activity" else (np.nan if data.dtype.kind == "f" else 0)
            array = group.create_array(
                key,
                shape=shape,
                dtype=data.dtype,
                fill_value=fill,
                dimension_names=list(DIMENSIONS[f.shape]),
                **kw,
            )
            attrs = cf_attributes(name)
            if "crs" not in group:
                attrs.pop("grid_mapping", None)
            if species is not None:
                attrs["solute"] = str(species)
            if transport is not None:
                attrs["transport"] = str(transport)
            if rounded:
                attrs |= {
                    "quantization": "quantization_info",
                    "quantization_nsb": self.storage.mantissa_bits,
                }
                if "quantization_info" not in group:
                    info = group.create_array("quantization_info", shape=(), dtype="int32")
                    info.attrs.update(QUANTIZATION_ATTRS)
            array.attrs.update(_clean_attrs(attrs))
        array = group[key]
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
        """Write one static array at `path` of `fields.zarr`, creating parent groups if needed.

        Parameters
        ----------
        path : str
            Path of the array inside `fields.zarr`, with `/` between groups.
        values : np.ndarray
            Values to write. An existing array is replaced.
        dimension_names : tuple[str, ...], optional
            Names of the dimensions.
        attrs : dict[str, object] | None, optional
            Attributes of the array.
        fill_value : object, optional
            Fill value, None to use `_FillValue` of `attrs` or zero.
        compressors : list | None, optional
            Zarr codecs, None for no compression.
        """
        group = self.root()
        *parents, name = path.split("/")
        for part in parents:
            group = group.require_group(part)
        data = np.asarray(values)
        if name in group:
            del group[name]
        raw_attrs = dict(attrs or {})
        if fill_value is None and "_FillValue" in raw_attrs:
            fill_value = raw_attrs["_FillValue"]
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
        array.attrs.update(_clean_attrs(raw_attrs))

    def write_state(
        self,
        name: str,
        values: np.ndarray,
        attrs: dict[str, object] | None = None,
        dimension_names: tuple[str, ...] = (),
    ) -> None:
        """Write one array of `final_state.zarr` in float64 (or string ids) for exact restart.

        Parameters
        ----------
        name : str
            Name of the array.
        values : np.ndarray
            Numbers, stored in float64, or string ids.
        attrs : dict[str, object] | None, optional
            Attributes of the array. Its `at` goes to the root group.
        dimension_names : tuple[str, ...], optional
            Names of the dimensions.
        """
        import zarr

        path = self.folder / "final_state.zarr"
        group = zarr.open_group(str(path), mode="a", zarr_format=3)
        raw_attrs = dict(attrs or {})
        root_attrs: dict[str, object] = {"format": FORMAT}
        if "at" in raw_attrs:
            at_val = raw_attrs.pop("at")
            if at_val is not None:
                root_attrs["at"] = str(at_val)
        group.attrs.update(_clean_attrs(root_attrs))
        arr = np.asarray(values)
        if name in group:
            del group[name]
        if arr.dtype.kind in "UST":
            data = arr.astype(str)
            array = group.create_array(
                name,
                shape=data.shape,
                dtype=str,
                dimension_names=list(dimension_names),
            )
        else:
            data = mask_sentinels(np.asarray(arr, dtype=np.float64))
            array = group.create_array(
                name,
                shape=data.shape,
                dtype="float64",
                fill_value=np.nan,
                dimension_names=list(dimension_names),
                compressors=[blosc(self.storage.compression_level)],
            )
        if data.size:
            array[...] = data
        if raw_attrs:
            array.attrs.update(_clean_attrs(raw_attrs))

    def write_table(self, name: str, frame) -> None:
        """Write one table of `TABLES` as `tables/<name>.parquet` with units and format footer.

        Parameters
        ----------
        name : str
            Name of a table in `TABLES`.
        frame : DataFrame
            Rows to add. A row with the same primary key replaces the old one.

        Raises
        ------
        ResultsError
            When the frame does not fit the columns of the table.
        """
        import pandas as pd
        import pyarrow as pa

        frame = frame.copy()
        for column, value in self.defaults.get(name, {}).items():
            if column in frame.columns:
                frame[column] = frame[column].where(frame[column].notna(), value)
            else:
                frame[column] = value
        frame = conform(name, frame, self.run_id)
        path = self.folder / "tables" / f"{name}.parquet"
        pk = list(TABLES[name].pk)
        if path.exists():
            frame = pd.concat([pd.read_parquet(path), frame], ignore_index=True)
        frame = frame.drop_duplicates(pk, keep="last")
        meta = {
            "hmp.schema": name,
            "hmp.format": str(FORMAT),
            "hmp.pk": ",".join(pk),
            "Conventions": "CF-1.11",
            "run_id": self.run_id,
            **self.footer,
        }
        try:
            write_parquet(
                path,
                frame.reset_index(drop=True),
                meta,
                schema=arrow_schema(name),
                compression_level=self.storage.compression_level,
            )
        except (pa.ArrowInvalid, pa.ArrowTypeError) as error:
            raise ResultsError(
                f"table {name} does not fit its columns in TABLES ({error}), fix the frame",
                code="E901",
            ) from None


def write_layer(folder: Path, name: str, frame) -> None:
    """tables/<name>.parquet: a GeoDataFrame as GeoParquet, with the box of each row and `FORMAT`.

    Parameters
    ----------
    folder : Path
        Run folder. From `RunFolder.path`.
    name : str
        Name of the table. Set in `pipeline.record.write_layers`.
    frame : GeoDataFrame
        Geometries and their columns. Set in `pipeline.record.write_layers`.
    """
    import pyarrow.parquet as pq

    target = folder / "tables" / f"{name}.parquet"
    target.parent.mkdir(exist_ok=True)
    frame.to_parquet(target, write_covering_bbox=True)
    table = pq.read_table(target)
    footer = {**(table.schema.metadata or {}), b"hmp.format": str(FORMAT).encode()}
    pq.write_table(table.replace_schema_metadata(footer), target)
