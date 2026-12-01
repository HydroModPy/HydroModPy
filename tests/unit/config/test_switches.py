"""A table never switches a process on or off by being written.

Each table of the configuration that holds an ``enabled`` switch either requires it, or
is always there, off by default, and requires it once the file writes another key. A table
that is always there and on by default, such as ``[display]``, only tunes what runs anyway,
so writing it switches nothing. A file written before the switch was required reads with
the value it meant then, through a ``fill`` row of the register, so each such table has its
row.
"""

from __future__ import annotations

import types
import typing
from collections.abc import Iterator
from fnmatch import fnmatchcase

import pytest
from pydantic import BaseModel

from hydromodpy.config.hydromodpy_config import HydroModPyConfig
from hydromodpy.core.config_kit.base import HydroModelBase
from hydromodpy.schema.changes import migrations_of


def _models(annotation: object) -> Iterator[tuple[str, type[BaseModel]]]:
    """Yield each model an annotation holds, with the path step it adds."""
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin is typing.Annotated:
        yield from _models(args[0])
    elif isinstance(annotation, type) and issubclass(annotation, BaseModel):
        yield "", annotation
    elif origin is dict:
        yield from ((".{*}" + step, model) for step, model in _models(args[1]))
    elif origin is list:
        yield from (("[*]" + step, model) for step, model in _models(args[0]))
    elif origin in (typing.Union, types.UnionType):
        for arg in args:
            yield from _models(arg)


def _switch_tables() -> dict[str, type[BaseModel]]:
    """Return each table path whose model holds a boolean ``enabled`` a written table sets.

    A table that is always there with its switch on is left out.
    """
    found: dict[str, type[BaseModel]] = {}
    pending: list[tuple[str, type[BaseModel], bool]] = [("", HydroModPyConfig, True)]
    seen: set[tuple[str, type[BaseModel]]] = set()
    while pending:
        path, model, always = pending.pop()
        if (path, model) in seen or path.count(".") > 8:
            continue
        seen.add((path, model))
        field = model.model_fields.get("enabled")
        if path and field is not None and field.annotation is bool:
            if not (always and field.default is True):
                found[path] = model
        for name, info in model.model_fields.items():
            there = info.default_factory is not None
            for step, child in _models(info.annotation):
                child_path = f"{path}.{name}{step}" if path else f"{name}{step}"
                pending.append((child_path, child, there and not step))
    return found


SWITCHES = _switch_tables()


def test_the_walk_finds_the_switches() -> None:
    assert {"flow.bc.{*}", "flow.sinks_sources.recharge", "geographic.river_network"} <= set(
        SWITCHES
    )


@pytest.mark.parametrize("path", sorted(SWITCHES))
def test_a_switch_is_always_written(path: str) -> None:
    model = SWITCHES[path]
    required = model.model_fields["enabled"].is_required()
    written = issubclass(model, HydroModelBase) and model.model_switch_written

    assert required or written, (
        f"[{path}] switches itself: make its enabled required, or set model_switch_written."
    )


@pytest.mark.parametrize("path", sorted(SWITCHES))
def test_a_file_written_before_keeps_its_meaning(path: str) -> None:
    rows = [
        row
        for row in migrations_of("config")
        if row.shape == "fill" and fnmatchcase(f"{path}.enabled", str(row.key).replace("[*]", "*"))
    ]

    assert rows, f"{path}.enabled needs a fill row in hydromodpy/schema/changes.toml"
