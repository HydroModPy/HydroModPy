"""Keep the unit a file writes when a change gives a plain number."""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from typing import Any

from hydromodpy.core.toml_io.merge import DELETE_SUFFIX, merge_toml_payloads
from hydromodpy.core.toml_io.overrides import nested_changes
from hydromodpy.core.toml_io.paths import strip_directive

KEPT_UNITS = {
    ("flow", "param", "*", "field", "value"): "unit",
    ("simulation", "time", "step_value"): "step_unit",
}
"""The keys whose text holds a unit the configuration keeps, and the key beside it that names it.

Every other quantity is converted when it is read, so a plain number over its text is in
the unit of the key. A test compares both with the configuration.
"""

_NUMBER_AND_UNIT = re.compile(r"\s*[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?\s*(?P<unit>\S.*?)\s*")


def keep_the_units(
    before: Mapping[str, Any], after: dict[str, Any], changes: Mapping[str, Any]
) -> None:
    """Give the plain numbers of *changes* in *after* the unit of the text they replace.

    *after* is the document *before* with *changes* merged on it, and it is written in
    place. ``"8.64 m/day"`` changed with 2 becomes ``"2 m/day"``. A change that names the
    unit, deletes it, or deletes a table on the way, has the last word.
    """
    for path, unit_key in KEPT_UNITS.items():
        _keep(before, after, changes, path, unit_key)


def merged_with_set(document: Mapping[str, Any], changes: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of *document* with *changes*, dotted paths to values, read as ``--set`` is."""
    return merged_keeping_units(document, nested_changes(changes))


def merged_keeping_units(document: Mapping[str, Any], changes: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of *document* with the nested *changes* merged, the units of texts kept."""
    merged = copy.deepcopy(merge_toml_payloads(document, cli_overrides=changes))
    keep_the_units(document, merged, changes)
    return merged


def _keep(before: Any, after: Any, changes: Any, path: tuple[str, ...], unit_key: str) -> None:
    if not all(isinstance(node, Mapping) for node in (before, after, changes)):
        return
    head, rest = path[0], path[1:]
    if rest:
        for key in list(changes) if head == "*" else [head]:
            if f"{key}{DELETE_SUFFIX}" not in changes:
                _keep(before.get(key), after.get(key), changes.get(key), rest, unit_key)
        return
    number, text = changes.get(head), before.get(head)
    if isinstance(number, bool) or not isinstance(number, int | float) or not isinstance(text, str):
        return
    if f"{head}{DELETE_SUFFIX}" in changes or any(strip_directive(k) == unit_key for k in changes):
        return
    held = _NUMBER_AND_UNIT.fullmatch(text)
    if held is not None:
        after[head] = f"{number!r} {held['unit']}"


__all__ = ["KEPT_UNITS", "keep_the_units", "merged_keeping_units", "merged_with_set"]
