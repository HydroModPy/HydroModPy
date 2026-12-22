"""[data]: one optional section per kind of data, the named maps and the volume closure.

What is written is loaded: a section that is there is read, no list says which. A kind the
model reads and nobody wrote is refused at load by `model/data_reads.py`.
"""

from __future__ import annotations

import warnings
from copy import copy
from functools import cache
from pathlib import Path
from typing import Annotated, Union, get_args

from pydantic import BaseModel, Field, create_model

from hydromodpy.options import Options, classes_of, entry_annotation
from hydromodpy.registry import with_plugins

from . import SECTIONS, SOURCES
from .climate import ClosureOptions
from .rasters import MapEntry


class DataBase(Options):
    """[data] the records and the maps of the catchment."""

    folder: Path | None = Field(
        None,
        description="Folder of the downloads and of the `data:` paths, the project folder by "
        "default. Several projects may name the same one. `--data-root` wins over it.",
    )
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


def _plugin_options() -> dict[str, list[type[Options]]]:
    """The options of the plugin sources, by kind of data.

    A plugin source `<kind>_<name>` carries its options class in `.options`, whose
    `source` field takes the one word `<name>`.
    """
    found: dict[str, list[type[Options]]] = {}
    for key, function in with_plugins("data.source", SOURCES).items():
        if key in SOURCES:
            continue
        options = getattr(function, "options", None)
        is_options = isinstance(options, type) and issubclass(options, Options)
        word = options.model_fields.get("source") if is_options else None
        kind = word and next(
            (k for k in SECTIONS if key in [f"{k}_{w}" for w in get_args(word.annotation)]), None
        )
        if kind:
            found.setdefault(kind, []).append(options)
        else:
            warnings.warn(
                f"plugin data source {key!r} cannot be named in a project: give the function "
                "an options class in `.options`, with source: Literal[<name>], and name the "
                "entry point <kind>_<name>",
                stacklevel=2,
            )
    return found


def _with_sources(section: type[Options], added: list[type[Options]]) -> type[Options]:
    """The section whose `sources` also reads the plugin options."""
    field = copy(section.model_fields["sources"])  # the shipped section keeps its own
    union = Union[(*classes_of(entry_annotation(field.annotation, list)), *added)]  # noqa: UP007
    entries = list[Annotated[union, Field(discriminator="source")]]
    return create_model(
        section.__name__, __base__=section, __doc__=section.__doc__, sources=(entries, field)
    )


@cache
def data_class() -> type[BaseModel]:
    """`DataBase` with one section per kind of `SECTIONS`, the plugin sources included."""
    added = _plugin_options()
    classes = {
        name: _with_sources(cls, added[name]) if name in added else cls
        for name, cls in SECTIONS.items()
    }
    sections = {
        name: (cls | None, Field(None, description=(cls.__doc__ or "").split("\n")[0]))
        for name, cls in classes.items()
    }
    return create_model("DataOptions", __base__=DataBase, __doc__=DataBase.__doc__, **sections)
