"""The run folder: its record, its Zarr and Parquet store, how to find it, read it and give it."""

from hydromodpy.registry import with_plugins

from . import formats

FORMATS = with_plugins(group="export.format", builtin=formats.FORMATS)
"""The export formats by name, built-in and from the entry points of `export.format`."""

from .catalog import compare, difference, find, note, query, table  # noqa: E402  (export reads FORMATS)
from .label import label  # noqa: E402
from .run import Run, open  # noqa: E402

__all__ = [
    "FORMATS",
    "Run",
    "compare",
    "difference",
    "find",
    "label",
    "note",
    "open",
    "query",
    "table",
]
