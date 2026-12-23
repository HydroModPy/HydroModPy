"""The search methods by name. A plugin of `hydromodpy.calibration.optimizer` adds a `Method`."""

from __future__ import annotations

from hydromodpy.errors import CalibrationError
from hydromodpy.registry import with_plugins

from ..method import Method
from ..parameters import Space
from . import bisection, chains, plans, populations, simplex, surrogates

METHODS = (
    plans.METHODS
    | bisection.METHODS
    | simplex.METHODS
    | populations.METHODS
    | surrogates.METHODS
    | chains.METHODS
)


def known_methods():
    """The methods of the library and of the plugins, frozen.

    Returns
    -------
    Mapping
        Name of each method -> its `Method` row.
    """
    return with_plugins("calibration.optimizer", METHODS)


def method_named(method: str | Method) -> tuple[str, Method]:
    """The name and the row of a method, given by its name or as its row.

    Parameters
    ----------
    method : str | Method
        Name of a method, or its row. From `calibration.options.method_of` or set in
        `calibration.search.Search.__init__`.

    Returns
    -------
    name : str
        Name of the method.
    row : Method
        Its `Method`.

    Raises
    ------
    CalibrationError
        When no method has this name.
    """
    if isinstance(method, Method):
        return method.propose.__name__, method
    known = known_methods()
    if method not in known:
        raise CalibrationError(
            f"no method {method!r}, the methods are {', '.join(sorted(known))}", code="E602"
        )
    return method, known[method]


def default_method(space: Space, signed: bool) -> str:
    """A bisection for one parameter with a signed misfit, the simplex otherwise.

    Parameters
    ----------
    space : Space
        Parameters of the search. From `calibration.methods.method_named`.
    signed : bool
        True when the targets give a signed misfit.

    Returns
    -------
    str
        Name of the method.
    """
    return "bisection" if signed and space.size == 1 else "scipy_nelder_mead"
