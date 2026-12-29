"""[data]: one optional section per kind of data, the named maps and the volume closure.

What is written is loaded: a section that is there is read, no list says which. A kind the
model reads and nobody wrote is refused at load by `model/data_reads.py`.
"""

from __future__ import annotations

from copy import copy
from functools import cache
from pathlib import Path
from typing import Annotated, Union, get_args

from pydantic import BaseModel, Field, ValidationError, create_model

from hydromodpy.events import warn
from hydromodpy.options import Options, classes_of, entry_annotation, expert, user
from hydromodpy.registry import with_plugins

from . import SECTIONS, SOURCES
from .climate import ClosureOptions
from .http import NetworkNumbers
from .rasters import MapEntry


class DataBase(Options):
    """[data] the records and the maps of the catchment."""

    folder: Path | None = user(
        None,
        unset="the project folder",
        examples=["../shared-data"],
        description="Folder that holds `downloads/` and the files of the `data:` paths. Several "
        "projects may name the same one. `--data-root` wins over it.",
    )
    closure: ClosureOptions | None = user(
        None,
        unset="no correction of the volume",
        examples=["gauge"],
        description='Close the water volume on a gauge: "gauge", a station code, or a table.',
    )
    maps: dict[str, MapEntry] = Field(
        default_factory=dict,
        examples=[{"k_map": "data:maps/k.tif"}],
        description="Named rasters that [model] reads: a path, a url or a table.",
    )
    network: NetworkNumbers = expert(
        NetworkNumbers(),
        description="Waits, retries, sizes and addresses of the downloads. No result depends on "
        "them.",
    )

    def declared_kinds(self) -> tuple[str, ...]:
        """The kinds of data written in the section, in the order of the schema.

        Returns
        -------
        tuple[str, ...]
            Names of the kinds of data that are written.
        """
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

    Returns
    -------
    dict[str, list[type[Options]]]
        Options classes of the plugin sources that can be named in a project, by kind of data.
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
            warn(
                f"plugin data source {key!r} cannot be named in a project: give the function "
                "an options class in `.options`, with source: Literal[<name>], and name the "
                "entry point <kind>_<name>",
            )
    return found


def _with_sources(section: type[Options], added: list[type[Options]]) -> type[Options]:
    """The section whose `sources` also reads the plugin options.

    Parameters
    ----------
    section : type[Options]
        Section class of one kind of data, from `data.SECTIONS`.
    added : list[type[Options]]
        Options classes of the plugin sources of this kind, from `data.options._plugin_options`.

    Returns
    -------
    type[Options]
        Subclass of the section, the shipped class is left unchanged.
    """
    field = copy(section.model_fields["sources"])  # the shipped section keeps its own
    union = Union[(*classes_of(entry_annotation(field.annotation, list)), *added)]  # noqa: UP007
    entries = list[Annotated[union, Field(discriminator="source")]]
    return create_model(
        section.__name__, __base__=section, __doc__=section.__doc__, sources=(entries, field)
    )


def _said(section: type[Options]) -> str:
    """The first line of the docstring of a section, without the name of its table.

    Parameters
    ----------
    section : type[Options]
        Section class whose docstring is read. Set in `data.options.data_class`.

    Returns
    -------
    str
        First line of the docstring, without the table name and with a capital first letter.
    """
    line = (section.__doc__ or "").split("\n")[0]
    said = line.partition("]")[2].lstrip(": ") or line
    return said[:1].upper() + said[1:]


def _example(kind: str, section: type[Options]) -> str:
    """The first service that is read by its name alone, or a file of the project.

    Parameters
    ----------
    kind : str
        Kind of data, a key of `data.SECTIONS`. Set in `data.options.data_class`.
    section : type[Options]
        Section class of this kind. Set in `data.options.data_class`.

    Returns
    -------
    str
        First source name accepted alone, else `data:<kind>`.
    """
    for source in classes_of(entry_annotation(section.model_fields["sources"].annotation, list)):
        word = get_args(source.model_fields["source"].annotation)[0]
        if word in ("file", "url"):
            continue
        try:
            section.model_validate(word)
        except ValidationError:
            continue
        return word
    return f"data:{kind}"


@cache
def data_class() -> type[BaseModel]:
    """`DataBase` with one section per kind of `SECTIONS`, the plugin sources included.

    Returns
    -------
    type[BaseModel]
        Model named DataOptions, one optional field per kind of data.
    """
    added = _plugin_options()
    classes = {
        name: _with_sources(cls, added[name]) if name in added else cls
        for name, cls in SECTIONS.items()
    }
    sections = {
        name: (
            cls | None,
            user(None, unset="not loaded", description=_said(cls), examples=[_example(name, cls)]),
        )
        for name, cls in classes.items()
    }
    return create_model("DataOptions", __base__=DataBase, __doc__=DataBase.__doc__, **sections)
