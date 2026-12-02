"""The ``set=`` of a run, as changes of its configuration.

``simulate(set={"K": 3.3e-3, "first_clim": "first"})`` is shorthand for dotted paths,
the grammar of ``--set``, and a dotted path is written as it is. So is the name of a
top-level section, as ``--set export=[]`` writes it. A name is the one
``hmp config targets`` lists for this project, so a run and a calibration call a value
alike, and a number is read in the unit the configuration declares for it, as in the
file. The changes are what the run applies to its configuration before its plan is
built, what it seals in ``config.toml`` and what ``lineage.overrides`` records.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from hydromodpy.core.exceptions import ConfigError, IncompatibleCapabilitiesError
from hydromodpy.core.toml_io.overrides import nested_changes
from hydromodpy.core.toml_io.paths import strip_directive

_NOT_A_TARGET: dict[str, str] = {"first_clim": "flow.sinks_sources.recharge.first_clim"}
"""Keywords that are no value a search moves: a rule that takes a word or a number."""


def override_changes(config: Any, overrides: Mapping[str, Any]) -> dict[str, Any]:
    """Return the dotted paths and values the *overrides* of a run stand for.

    A dotted path stands for itself, and so does the name of a top-level section: the
    configuration validates it when it takes the change. A name nothing answers to is refused with the names this project offers.
    """
    if not overrides:
        return {}
    from hydromodpy.calibration.targets import calibration_targets, targets_by_name

    targets = targets_by_name(calibration_targets(config))
    changes: dict[str, Any] = {}
    for name, value in overrides.items():
        if "." in name:
            changes[name] = value
        elif name in _NOT_A_TARGET:
            changes[_NOT_A_TARGET[name]] = value
        elif name in targets:
            changes[targets[name].path] = value
        elif strip_directive(name) in type(config).model_fields:
            changes[name] = value
        else:
            raise ConfigError(_unknown_override(config, name, targets))
    return changes


def load_with_set(
    source: Any,
    base: str | os.PathLike[str] | None,
    overrides: Mapping[str, Any],
    *,
    source_path: Path | None = None,
) -> Any:
    """Return the configuration of *source* with the *overrides* of a run applied.

    A document that is valid alone takes the changes on its configuration, so a number
    is read in the unit the document declares. One that is valid only with its changes
    is read together with them, as ``hmp check --set`` reads it. A plain number there
    has no unit to keep, so it is refused over a text such as ``"8.64 m/day"``.
    """
    from hydromodpy.config.hydromodpy_config import ROOT_CONFIG, HydroModPyConfig
    from hydromodpy.config.loading import load, read_document
    from hydromodpy.project.request import is_a_path

    try:
        declared = load(source, base, source_path=source_path)
    except (ConfigError, IncompatibleCapabilitiesError) as alone:
        sections = HydroModPyConfig.model_fields
        if not overrides or not all(
            "." in name or strip_directive(name) in sections for name in overrides
        ):
            raise
        cfg = load(source, base, changes=overrides, source_path=source_path)
        document = read_document(source, root=ROOT_CONFIG) if is_a_path(source) else source
        _refuse_a_number_without_its_unit(document, overrides, alone)
        return cfg
    changes = override_changes(declared, overrides)
    return declared.with_changes(changes) if changes else declared


def _refuse_a_number_without_its_unit(
    document: Any, overrides: Mapping[str, Any], alone: Exception
) -> None:
    """Refuse a plain number of *overrides* over a text of *document*, which may hold a unit."""
    from hydromodpy.config.loading import json_object

    document = (
        json_object(document, where="The document") if isinstance(document, str) else document
    )

    def walk(written: Any, changes: Mapping[str, Any], path: tuple[str, ...]) -> None:
        for key, value in changes.items():
            held = written.get(key) if isinstance(written, Mapping) else None
            if isinstance(value, Mapping):
                walk(held, value, (*path, key))
            elif isinstance(value, int | float) and not isinstance(value, bool):
                if isinstance(held, str):
                    raise ConfigError(
                        f"--set {'.'.join((*path, key))}={value} gives a number and no unit, and "
                        f"the file writes {held!r}. The unit of the file cannot be kept here, "
                        "because the file is not valid without --set. Write the unit in the "
                        f"value, or correct the file. Without --set it says: {alone}"
                    ) from alone

    walk(document, nested_changes(overrides), ())


def _unknown_override(config: Any, name: str, targets: Mapping[str, Any]) -> str:
    """Say why *name* is no override of this project, and what it can write instead."""
    if name == "thickness":
        kind = config.domain.depth_model.kind
        return (
            f"thickness overrides domain.depth_model.thickness, and depth_model kind "
            f"{kind!r} has no thickness. Change [domain.depth_model] in the "
            "configuration instead."
        )
    available = ", ".join(sorted({*targets, *_NOT_A_TARGET}))
    return f"Unknown parameter '{name}'. Available: {available}"


__all__ = ["load_with_set", "override_changes"]
