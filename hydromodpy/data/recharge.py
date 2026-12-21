"""Recharge records, [data.recharge]: a synthetic series, or a file of the data folder.

A record is a series at one point: its stamps (the start of each sample), its values and
the unit they are written in. The Model converts it to m/s.

A file source reads a folder of the v2 layout: `recharge_file_LOC.csv` names the station
(`id,x,y,crs,unit`) and `recharge_file_<id>_<start>_<end>_<step>.csv` holds the series
(`datetime,value`).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from hydromodpy.call import Call, require_path
from hydromodpy.errors import DataError


class RechargeSource(BaseModel):
    """One entry of [data.recharge] sources."""

    model_config = ConfigDict(extra="forbid")
    source: Literal["synthetic", "file"]
    values: list[float] | float | None = Field(
        None,
        description="Synthetic values, one per day or one for all, in the unit of the recharge.",
    )
    path: Path | None = Field(
        None, description="Folder of the file source, relative to the project."
    )
    default_crs: str | None = Field(None, description="CRS of a station file that names none.")


class RechargeData(BaseModel):
    """[data.recharge]"""

    model_config = ConfigDict(extra="forbid")
    sources: list[RechargeSource] = Field(default_factory=list)


@dataclass(frozen=True)
class Record:
    """A series at one point: sample starts, values in `unit`, and where it comes from."""

    stamps: np.ndarray  # datetime64[s]
    values: np.ndarray  # float64
    unit: str
    source: str
    sha256: str | None = None


def synthetic(source: RechargeSource, call: Call, start, end_inclusive, unit: str) -> Record:
    """One value per day from the start to the last day included, broadcast when one value."""
    import pandas as pd

    stamps = pd.date_range(pd.Timestamp(start), pd.Timestamp(end_inclusive), freq="D").to_numpy(
        dtype="datetime64[s]"
    )
    values = np.atleast_1d(
        np.asarray(source.values if source.values is not None else 0.0, dtype=float)
    )
    if values.size == 1:
        values = np.full(stamps.size, values[0])
    if values.size != stamps.size:
        raise DataError(
            f"[data.recharge] a synthetic source holds {values.size} values for {stamps.size} days",
            code="E201",
        )
    return Record(stamps=stamps, values=values, unit=unit, source="synthetic")


def from_file(source: RechargeSource, call: Call, start, end_inclusive, unit: str) -> Record:
    """The series of the one station of a recharge folder."""
    import pandas as pd

    if source.path is None:
        raise DataError("[data.recharge] a file source needs a path", code="E201")
    folder = source.path if source.path.is_absolute() else call.data_root / source.path
    require_path(call.bounds, folder, "a recharge folder")
    loc = pd.read_csv(folder / "recharge_file_LOC.csv")
    if len(loc) != 1:
        raise DataError(
            f"{folder}: one recharge station is read in this version, the file names {len(loc)}",
            code="E201",
        )
    station = str(loc["id"].iloc[0])
    files = sorted(folder.glob(f"recharge_file_{station}_*.csv"))
    if len(files) != 1:
        raise DataError(
            f"{folder}: one series file of station {station} is expected, found {len(files)}",
            code="E201",
        )
    series = pd.read_csv(files[0], parse_dates=["datetime"])
    stamps = series["datetime"].to_numpy(dtype="datetime64[s]")
    sha = hashlib.sha256(files[0].read_bytes()).hexdigest()
    file_unit = str(loc["unit"].iloc[0]) if "unit" in loc.columns else unit
    return Record(
        stamps=stamps,
        values=series["value"].to_numpy(dtype=float),
        unit=file_unit,
        source="file",
        sha256=sha,
    )


def load(data: RechargeData, call: Call, start, end_inclusive, unit: str) -> Record | None:
    """The record of the first source, or None when there is none."""
    if not data.sources:
        return None
    s = data.sources[0]
    return SOURCES[s.source](s, call, start, end_inclusive, unit)


SOURCES = {"synthetic": synthetic, "file": from_file}
