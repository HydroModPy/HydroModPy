"""Registries are dicts written at the end of the file of their concept.

The `__init__.py` of a folder gathers the dicts of its files in one line, and
`with_plugins` adds the entry points of one `importlib.metadata` group, then freezes the
result. Nothing registers at import, so the order of imports never matters.

The rules for a plugin:

- the entry-point name is the name the registry serves;
- a name the build already ships is ignored, with a warning;
- two plugins with one name: the name is not served, with a warning;
- a plugin that fails to import is noted and never raises.
"""

from __future__ import annotations

import warnings
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from importlib import metadata
from types import MappingProxyType

PREFIX = "hydromodpy."
"""Entry-point groups are `hydromodpy.<group>`."""


@dataclass(frozen=True)
class PluginNote:
    """Why one entry point is not served.

    Parameters
    ----------
    group : str
        Entry-point group, without the `hydromodpy.` prefix.
    name : str
        Name of the entry point.
    value : str
        Object the entry point names.
    reason : str
        Why it is not served.
    """

    group: str
    name: str
    value: str
    reason: str


@cache
def installed() -> metadata.EntryPoints:
    """The entry points of the environment, read once: a registry is asked many times in a run.

    Returns
    -------
    metadata.EntryPoints
        Entry points of the environment.
    """
    return metadata.entry_points()


def entry_points(group: str) -> list[metadata.EntryPoint]:
    """The entry points of one group of the installed distributions, sorted by name.

    Parameters
    ----------
    group : str
        Entry-point group, without the `hydromodpy.` prefix.

    Returns
    -------
    list[metadata.EntryPoint]
        Entry points of the group, sorted by name.
    """
    return sorted(installed().select(group=PREFIX + group), key=lambda e: (e.name, e.value))


def plugins(
    group: str, builtin: Mapping[str, object]
) -> tuple[dict[str, object], list[PluginNote]]:
    """Load the entry points of a group: (served objects by name, notes on the others).

    Parameters
    ----------
    group : str
        Entry-point group, without the `hydromodpy.` prefix.
    builtin : Mapping[str, object]
        Registry that the build ships, whose names no plugin replaces.

    Returns
    -------
    served : dict[str, object]
        Loaded objects by name.
    notes : list[PluginNote]
        One note per refused plugin.
    """
    found = entry_points(group)
    counts: dict[str, int] = {}
    for ep in found:
        counts[ep.name] = counts.get(ep.name, 0) + 1
    served: dict[str, object] = {}
    notes: list[PluginNote] = []
    for ep in found:
        if ep.name in builtin:
            notes.append(
                PluginNote(group, ep.name, ep.value, "the name is already shipped by HydroModPy")
            )
            continue
        if counts[ep.name] > 1:
            notes.append(PluginNote(group, ep.name, ep.value, "two plugins declare this name"))
            continue
        try:
            served[ep.name] = ep.load()
        except Exception as exc:  # noqa: BLE001 - a broken plugin must not break the library
            notes.append(
                PluginNote(group, ep.name, ep.value, f"import failed: {type(exc).__name__}: {exc}")
            )
    return served, notes


def with_plugins(group: str, builtin: Mapping[str, object]) -> Mapping[str, object]:
    """The built-in dict plus the plugins of `group`, frozen. Each refused plugin warns.

    Parameters
    ----------
    group : str
        Entry-point group, without the `hydromodpy.` prefix.
    builtin : Mapping[str, object]
        Registry that the build ships.

    Returns
    -------
    Mapping[str, object]
        Read-only dict of the built-in names and the served plugins.
    """
    served, notes = plugins(group, builtin)
    for note in notes:
        warnings.warn(
            f"plugin {note.name!r} of {PREFIX}{note.group} ({note.value}) is not served: {note.reason}",
            stacklevel=2,
        )
    return MappingProxyType({**builtin, **served})


def freeze(d: Mapping[str, object]) -> Mapping[str, object]:
    """A read-only view of a registry, so no run writes into it.

    Parameters
    ----------
    d : Mapping[str, object]
        Registry to copy.

    Returns
    -------
    Mapping[str, object]
        Read-only view of a copy of the registry.
    """
    return MappingProxyType(dict(d))


GROUPS = {
    "solver": "a solver module (KIND, SUPPORTS, MESHES, Options, build, run, read)",
    "data.source": "a data source function",
    "export.format": "an export format or a run view",
    "terrain.engine": "a terrain engine module",
    "mesh.engine": "a mesh engine function that returns a Grid",
    "calibration.evaluator": "a `Kind` of target: its options, what it gets ready, and the cost of a trial",
    "calibration.optimizer": "a `Method` of search: a generator that yields points and gets their trials",
    "figure": "a function that draws a run, a session or the sites of a campaign",
}
"""The eight entry-point groups."""
