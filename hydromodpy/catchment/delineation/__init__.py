"""The Whitebox environment of the process, and the two helpers that read a backend.

One process holds one Whitebox environment. ``get_whitebox_backend`` builds it on the first
call and returns the same object after. Importing this package does not load
``whitebox_workflows``, so the classes of the backend are imported from
``hydromodpy.catchment.delineation.whitebox_workflows_backend``.
"""

from __future__ import annotations

from functools import cache
from importlib.metadata import PackageNotFoundError, requires
from typing import TYPE_CHECKING

from hydromodpy.core.exceptions import TerrainError

if TYPE_CHECKING:
    from hydromodpy.catchment.delineation.whitebox_workflows_backend import (
        WhiteboxWorkflowsBackend,
    )

WHITEBOX_DISTRIBUTION = "whitebox-workflows"
"""The pip name of the Whitebox wheel. Its pin is read from the metadata of HydroModPy."""


def whitebox_requirement() -> str:
    """Return the Whitebox requirement HydroModPy declares, such as ``whitebox-workflows==1.3.5``.

    A conda build of HydroModPy lists the wheel in its metadata but cannot install it,
    because the wheel has no source and a proprietary license. The bare name is returned
    when the metadata holds no pin.
    """
    try:
        declared = requires("hydromodpy") or []
    except PackageNotFoundError:
        declared = []
    for requirement in declared:
        spec = requirement.split(";", 1)[0].strip()
        if spec.replace("_", "-").lower().startswith(WHITEBOX_DISTRIBUTION):
            return spec
    return WHITEBOX_DISTRIBUTION


def whitebox_missing_message(cause: object) -> str:
    """Say that Whitebox is missing, what needs it and the pip command that adds it."""
    return (
        f"The Whitebox backend is not available ({cause}). HydroModPy needs the "
        f"{WHITEBOX_DISTRIBUTION} wheel for the default terrain engine and for the hydrography "
        f'rasters. Install it in this environment with: pip install "{whitebox_requirement()}". '
        "conda-forge does not carry it, so a conda install of HydroModPy adds it with pip."
    )


@cache
def get_whitebox_backend() -> WhiteboxWorkflowsBackend:
    """Return the one Whitebox facade of the process, built on the first call."""
    try:
        from hydromodpy.catchment.delineation.whitebox_workflows_backend import (
            WhiteboxWorkflowsBackend,
        )
    except ImportError as exc:
        raise TerrainError(whitebox_missing_message(exc)) from exc
    return WhiteboxWorkflowsBackend()


def clear_whitebox_backend_cache() -> None:
    """Drop the shared facade, so the next call builds a new one (used by tests)."""
    get_whitebox_backend.cache_clear()


def resolve_delineation_backend(backend: object | None = None) -> object:
    """Return the injected backend, or the Whitebox facade of the process."""
    if backend is not None:
        return backend
    return get_whitebox_backend()


def backend_has_callables(backend: object, component_name: str, *method_names: str) -> bool:
    """Return true when one backend component exposes all named methods."""
    component = getattr(backend, component_name, None)
    if component is None:
        return False
    return all(callable(getattr(component, method_name, None)) for method_name in method_names)
