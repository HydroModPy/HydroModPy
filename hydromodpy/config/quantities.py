"""The quantities of a project a calibration can look for, and the short name of each one.

A quantity is a number of the aquifer, of the soil, of a lake... that is marked in its options class:
`fit = "log"` or `fit = "linear"` on its line, which is also how a search walks between its bounds.
To make another number one that can be fitted, add this word to its line. Nothing else is written.

A parameter named like a quantity needs no key: `[calibration.parameters.capacity]` finds
`model.soil.capacity`. The name is looked for in the project itself, so a lake or a well has to be
there. Nothing is guessed: two lakes have two `bed_leakance`, and the refusal gives their keys.

A map or zones are never replaced by one value. The refusal gives the key that moves them whole.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from pydantic.fields import FieldInfo

from hydromodpy.config.load import keys_of
from hydromodpy.config.schema import ProjectBase
from hydromodpy.errors import ConfigError, nearest
from hydromodpy.options import Options, entry_annotation, word_of

TOUCHED = ("model", "data", "solver")
"""The sections a parameter may write. The others move the cells or the steps, so the targets too."""

LEFT_OUT = ("recharge_estimates",)
"""Tables that only compare methods. The simulation does not read them, so a search finds nothing."""

LISTING = "`hmp explain calibration.parameters --project <file>` lists them"


@dataclass(frozen=True)
class Quantity:
    """One number of a project a calibration can look for.

    Parameters
    ----------
    key : str
        Dotted key of the project.
    name : str
        Short name a parameter may have, empty for a number inside a quantity, such as one zone.
    scale : Literal['linear', 'log']
        How a search walks between the bounds.
    now : str
        What the project holds, in words with the unit.
    words : str, optional
        Other names a reader may know it by.
    """

    key: str
    name: str
    scale: Literal["linear", "log"]
    now: str
    words: str = ""


def quantities_of(project: ProjectBase) -> list[Quantity]:
    """Every quantity of a project a calibration can look for, in the order of its sections.

    Parameters
    ----------
    project : ProjectBase
        Project to read.

    Returns
    -------
    list[Quantity]
        Quantities, the ones that are not written too.
    """
    sections = ((name, getattr(project, name)) for name in TOUCHED)
    return [q for name, at in sections if at is not None for q in _inside(at, name)]


def quantity_named(project: ProjectBase, name: str) -> Quantity:
    """The quantity a parameter without a key looks for.

    A quantity written directly in [model] comes first, so `K` is the one of the aquifer and not
    the one of a barrier.

    Parameters
    ----------
    project : ProjectBase
        Project to read.
    name : str
        Name of the parameter.

    Returns
    -------
    Quantity
        The only quantity of this name.

    Raises
    ------
    ConfigError
        When the project has no quantity of this name, or several.
    """
    known = [q for q in quantities_of(project) if q.name]
    found = [q for q in known if q.name == name]
    found = [q for q in found if q.key == f"model.{name}"] or found
    if len(found) == 1:
        return found[0]
    where = f"[calibration.parameters.{name}]"
    if found:
        keys = " or ".join(f'key = "{q.key}"' for q in found)
        raise ConfigError(
            f"{where} names {len(found)} quantities of this project, write {keys}", code="E101"
        )
    called = [q for q in known if name.casefold() in q.words.casefold().split()]
    if called:
        hint = f", did you mean {' or '.join(f'{q.name} ({q.key})' for q in called)}?"
    else:
        hint = nearest(name, {q.name for q in known})
    raise ConfigError(f"{where} names no quantity of this project{hint} ({LISTING})", code="E101")


def refuse_another_way(project: ProjectBase, key: str) -> None:
    """Refuse to put one value where the project holds a map, zones or a record.

    A name the project does not have, such as a mistyped zone, is refused too: writing it would add
    a zone that no cell reads.

    Parameters
    ----------
    project : ProjectBase
        Project to read.
    key : str
        Dotted key a parameter writes.

    Raises
    ------
    ConfigError
        When one value would replace something else, or the key names what is not there.
    """
    at: Any = project
    table: Any = None
    path = keys_of(key.removesuffix(".value"))
    for rank, name in enumerate(path):
        if isinstance(at, Mapping):
            if name not in at:
                above = ".".join(path[:rank])
                raise ConfigError(f"{above} has no {name}{nearest(name, at)}", code="E101")
            at = at[name]
        else:
            table, at = at, getattr(at, name, None)
    way, place = _other_way(at), ".".join(path)
    if way is None and at is None and isinstance(table, Options):
        # writing `bottom` takes `thickness` away, and its map with it
        ways = [group for group in type(table).choices if path[-1] in group]
        beside = {one: _other_way(getattr(table, one)) for group in ways for one in group}
        lost = next((one for one, how in beside.items() if how), None)
        if lost is not None:
            above = ".".join(path[:-1])
            raise ConfigError(
                f"{place} would replace {above}.{lost}, given by {beside[lost]}: write "
                f"{place} in the project first to do without it",
                code="E101",
            )
    if way is None:
        return
    whole = [f'"{q.key}"' for q in quantities_of(project) if q.key.startswith(f"{place}.")]
    remedy = f"write key = {' or '.join(whole)}" if whole else "write one value there first"
    raise ConfigError(
        f"{place} is given by {way}, which one value would replace: {remedy}", code="E101"
    )


def _inside(
    options: Options, above: str, *, named: bool = True, alone: bool = False
) -> Iterator[Quantity]:
    """Walk the marked numbers of a table.

    Parameters
    ----------
    options : Options
        Table of the project.
    above : str
        Dotted key of the table.
    named : bool, optional
        False inside a quantity, whose own numbers have a key and no short name.
    alone : bool, optional
        True for a quantity given by one value: a factor beside it would say the same thing twice.

    Yields
    ------
    Quantity
        One number a calibration can look for.
    """
    for name, field in type(options).model_fields.items():
        at, key, scale = getattr(options, name), f"{above}.{name}", word_of(field, "fit")
        if name in LEFT_OUT:
            continue
        if entry_annotation(field.annotation, dict) is not None:
            for one, entry in (at or {}).items():
                if isinstance(entry, Options):
                    yield from _inside(entry, f"{key}.{one}", named=named)
                elif scale:
                    yield Quantity(f"{key}.{one}", "", scale, _now(entry, field, options))
        elif scale and not alone:
            words = word_of(field, "words")
            yield Quantity(key, name if named else "", scale, _now(at, field, options), words)
            if isinstance(at, Options):
                yield from _inside(at, key, named=False, alone=_other_way(at) is None)
        elif isinstance(at, Options):
            yield from _inside(at, key, named=named)


def _other_way(at: Any) -> str | None:
    """What gives a quantity in place of one value: `map`, `zones`, `path`...

    Parameters
    ----------
    at : Any
        What the project holds at the key of a quantity.

    Returns
    -------
    str | None
        The key that gives it, with its text. None for one value or for nothing.
    """
    if not isinstance(at, Options):
        return None
    if "value" not in type(at).model_fields:
        return "a table"
    if at.value is not None:
        return None
    ways = (way for group in type(at).choices for way in group)
    way = next((way for way in ways if getattr(at, way) is not None), None)
    said = getattr(at, way) if way else None
    return f'{way} = "{said}"' if isinstance(said, str) else way


def _now(at: Any, field: FieldInfo, table: Options) -> str:
    """What a project holds at a quantity, in words.

    Parameters
    ----------
    at : Any
        Value of the key.
    field : FieldInfo
        Field of the key.
    table : Options
        Table that holds the key.

    Returns
    -------
    str
        The value with its unit, what gives it when it is not one value, or "not written".
    """
    if (way := _other_way(at)) is not None:
        return way
    unit = getattr(table, "unit", None) if entry_annotation(field.annotation, dict) else None
    if isinstance(at, Options):
        inner = type(at).model_fields["value"]
        unit = getattr(at, "unit", None) or word_of(inner, "unit")
        at = at.value
    if at is None:
        return "not written"
    unit = unit or word_of(field, "unit")
    return at if isinstance(at, str) else f"{at:g} {'' if unit == '-' else unit}".strip()
