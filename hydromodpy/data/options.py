"""[data]: one optional section per kind of data, the named maps and the volume closure.

What is written is loaded: a section that is there is read, no list says which. A kind the
model reads and nobody wrote is refused at load by `model/data_reads.py`.
"""

from __future__ import annotations

from functools import cache

from pydantic import BaseModel, Field, create_model

from hydromodpy.options import Options

from . import SECTIONS
from .climate import ClosureOptions
from .rasters import MapEntry


class DataBase(Options):
    """[data] the records and the maps of the catchment."""

    closure: ClosureOptions | None = Field(
        None, description='Close the water volume on a gauge: "gauge", a station, or a table.'
    )
    maps: dict[str, MapEntry] = Field(
        default_factory=dict, description="Named rasters [model] reads: a path, a url or a table."
    )

    def declared_kinds(self) -> tuple[str, ...]:
        """The kinds of data written in the section, in the order of the schema."""
        extra = DataBase.model_fields
        return tuple(
            name
            for name in type(self).model_fields
            if name not in extra and getattr(self, name) is not None
        )


@cache
def data_class() -> type[BaseModel]:
    """`DataBase` with one section per kind of `SECTIONS`."""
    sections = {
        name: (cls | None, Field(None, description=(cls.__doc__ or "").split("\n")[0]))
        for name, cls in SECTIONS.items()
    }
    return create_model("DataOptions", __base__=DataBase, __doc__=DataBase.__doc__, **sections)
