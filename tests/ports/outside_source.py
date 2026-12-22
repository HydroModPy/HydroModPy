"""A data source an outside package brings, as an entry point of `hydromodpy.data.source`."""

from __future__ import annotations

from typing import Literal

import numpy as np
from pydantic import Field

from hydromodpy.call import Call
from hydromodpy.data.source import Loaded, Record, Request, source
from hydromodpy.options import Options


class FlatTide(Options):
    """A sea level held at one value."""

    source: Literal["flat_tide"] = "flat_tide"
    value: float = Field(description="Level of the sea, m.")


@source("sea_level", "flat_tide", period="required")
def sea_level_flat_tide(spec: FlatTide, request: Request, call: Call) -> Loaded:
    """One value on the first day of the run."""
    record = Record(
        stamps=np.array([request.start], dtype="datetime64[s]"),
        values=np.array([spec.value]),
        unit="m",
        source="flat_tide",
        variable="sea_level",
    )
    return Loaded("sea_level", records=(record,))


sea_level_flat_tide.options = FlatTide
