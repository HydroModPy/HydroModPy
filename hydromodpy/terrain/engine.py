"""The terrain port: seven functions on rasters that a terrain engine provides."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

NODATA = -32768
"""No-data value of a pointer, an accumulation and a stream raster."""

D8_WBT = {
    1: (-1, 1),
    2: (0, 1),
    4: (1, 1),
    8: (1, 0),
    16: (1, -1),
    32: (0, -1),
    64: (-1, -1),
    128: (-1, 0),
}
"""(row, column) offset of the receiver of each D8 code, `d8_wbt` convention."""


@dataclass(frozen=True)
class Engine:
    """The seven members of the port."""

    condition: Callable
    d8_pointer: Callable
    accumulation: Callable
    streams: Callable
    delineate: Callable
    mass_flux: Callable
    trace_downstream: Callable
