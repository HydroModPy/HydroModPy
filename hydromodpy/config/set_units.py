"""Keep the unit a file writes when ``--set`` gives a plain number."""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from hydromodpy.config.hydromodpy_config import HydroModPyConfig
from hydromodpy.core.config_kit.written import written_payload
from hydromodpy.core.exceptions import ConfigError, IncompatibleCapabilitiesError
from hydromodpy.core.toml_io.merge import DELETE_SUFFIX
from hydromodpy.core.toml_io.paths import strip_directive

UNIT_KEY = "unit"
"""The key that holds the unit of the ``value`` beside it, as in ``[flow.param.K.field]``."""


def keep_the_units(
    before: Mapping[str, Any],
    after: dict[str, Any],
    layers: Sequence[Mapping[str, Any]],
    *,
    base: str | os.PathLike[str],
) -> None:
    """Write in *after* the units of *before* that a plain number of *layers* would lose.

    *after* is the document *before* with the layers of ``--set`` merged on it. A value
    such as ``"8.64 m/day"`` holds its unit, so a number merged over it has none. The unit
    is the one the configuration of *before* keeps beside its value, as in a run of a file.
    """
    found = [item for layer in layers for item in numbers_over_texts(before, layer)]
    if not found:
        return
    try:
        declared = written_payload(HydroModPyConfig.from_dict(before, base_dir=base))
    except (ConfigError, IncompatibleCapabilitiesError) as alone:
        raise number_without_its_unit(found[0], alone) from alone
    for path, _number, _text in found:
        kept: Any = declared
        table: Any = after
        for part in path[:-1]:
            kept = kept.get(part) if isinstance(kept, Mapping) else None
            table = table.get(part) if isinstance(table, Mapping) else None
        if not isinstance(kept, Mapping) or not isinstance(table, dict):
            continue
        # A change that names the unit, or deletes it, has the last word.
        if UNIT_KEY in kept and UNIT_KEY not in table and not _names_the_unit(layers, path[:-1]):
            table[UNIT_KEY] = kept[UNIT_KEY]


def _names_the_unit(layers: Sequence[Mapping[str, Any]], table: tuple[str, ...]) -> bool:
    """Whether a layer writes or deletes the unit of *table*."""
    for layer in layers:
        node: Any = layer
        for part in table:
            node = node.get(part) if isinstance(node, Mapping) else None
        if isinstance(node, Mapping) and any(strip_directive(key) == UNIT_KEY for key in node):
            return True
    return False


def numbers_over_texts(
    written: Any, changes: Mapping[str, Any], path: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], float, str]]:
    """Give each plain number of *changes* over a text of *written*, with its path and the text."""
    for key, value in changes.items():
        held = written.get(key) if isinstance(written, Mapping) else None
        if f"{key}{DELETE_SUFFIX}" in changes:
            held = None
        if isinstance(value, Mapping):
            yield from numbers_over_texts(held, value, (*path, key))
        elif isinstance(value, int | float) and not isinstance(value, bool):
            if isinstance(held, str):
                yield (*path, key), value, held


def number_without_its_unit(
    found: tuple[tuple[str, ...], float, str], alone: Exception
) -> ConfigError:
    """Return the refusal of a number whose unit is not known, *alone* the fault of the file."""
    path, number, text = found
    return ConfigError(
        f"--set {'.'.join(path)}={number} gives a number and no unit, and the file writes "
        f"{text!r}. The unit of the file cannot be kept here, because the file is not valid "
        "without --set. Write the unit in the value, or correct the file. Without --set it "
        f"says: {alone}"
    )
