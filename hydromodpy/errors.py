"""Errors of HydroModPy: thirteen categories, one stable code per refusal.

A refusal is `raise ConfigError("unknown key x", code="E101")`. The category says who
has to act, the code says what is wrong, and `CODES` lists every code with its meaning.
A code that is not in `CODES`, or that belongs to another category, is refused. The
message of an error is one line, `HMPY.E101: unknown key x`. The command line reads
`exit_code_for` and `error_code`. A caller that needs one precise case reads `err.code`,
it does not catch a class.
"""

from __future__ import annotations

import difflib
from collections.abc import Iterable
from typing import Any, ClassVar

PREFIX = "HMPY."


# %% building an error
def _restore(cls: type, args: tuple[Any, ...], state: dict[str, Any]) -> Any:
    """Rebuild an error in another process, with its code and its context.

    Parameters
    ----------
    cls : type
        Class of the error to rebuild.
    args : tuple[Any, ...]
        Value of `args` of the original error, from `errors.HmpError.__reduce__`.
    state : dict[str, Any]
        Attributes of the original error, its `__dict__`, from `errors.HmpError.__reduce__`.

    Returns
    -------
    Any
        Copy of the error, built without a call to `__init__`.
    """
    error = cls.__new__(cls)
    error.args = args
    error.__dict__.update(state)
    return error


def nearest(name: str, known: Iterable[str]) -> str:
    """Build the end of the refusal of an unknown name.

    The end reads `, did you mean a or b?`, or gives a short list of the known names.

    Parameters
    ----------
    name : str
        Unknown name that is refused.
    known : Iterable[str]
        Names that are accepted, in any order.

    Returns
    -------
    str
        Suggestion of up to three close names, else the list of the known ones when there are 1 to
        20, else an empty string.
    """
    known = sorted(known)
    close = difflib.get_close_matches(name, known, n=3)
    if close:
        return f", did you mean {' or '.join(close)}?"
    return f", use one of {', '.join(known)}" if 0 < len(known) <= 20 else ""


# %% the categories
class HmpError(Exception):
    """Base of every error of HydroModPy, and the category of a failure with no other."""

    default_code: ClassVar[str] = "E000"
    exit: ClassVar[int] = 1

    def __init__(self, message: str = "", *, code: str | None = None) -> None:
        """Build an error from its message and its code.

        Parameters
        ----------
        message : str, optional
            Description of the refusal, printed on one line.
        code : str | None, optional
            Refusal code, a key of `errors.CODES` whose category is the class or one of its parents.
            None takes `default_code` of the class.

        Raises
        ------
        ValueError
            When the code is not in `errors.CODES` or belongs to another category.
        """
        code = code or self.default_code
        entry = CODES.get(code)
        if entry is None:
            raise ValueError(f"{PREFIX}E000: unknown error code {code!r}, see errors.CODES")
        if not issubclass(type(self), entry[0]):
            raise ValueError(
                f"{PREFIX}E000: code {code} belongs to {entry[0].__name__}, "
                f"not to {type(self).__name__}"
            )
        super().__init__(message)
        self.message = message
        self.code = code

    def __str__(self) -> str:
        """Format the error as one line, `HMPY.Exxx: message`.

        Returns
        -------
        str
            The code with its prefix, followed by the message when there is one.
        """
        line = " ".join(self.message.split())
        return f"{PREFIX}{self.code}: {line}" if line else f"{PREFIX}{self.code}"

    def __reduce__(self) -> tuple[Any, ...]:
        """Tell pickle how to rebuild the error in another process.

        Returns
        -------
        tuple[Any, ...]
            The function `errors._restore` and its arguments (class, `args`, `__dict__`).
        """
        return (_restore, (type(self), self.args, self.__dict__))

    @property
    def exit_code(self) -> int:
        """The exit code of the command line for this failure."""
        return EXIT_OF_CODE.get(self.code, self.exit)


class UsageError(HmpError):
    """The command or the call asks for something it cannot do as written."""

    default_code = "E001"
    exit = 2


class NotFoundError(HmpError, FileNotFoundError):
    """What is named is not there: a file, a run, a project."""

    default_code = "E002"
    exit = 10


class ConfigError(HmpError):
    """The configuration is wrong, missing, too new or out of the bounds of the call."""

    default_code = "E100"
    exit = 14


class DataError(HmpError):
    """Input data is absent, invalid, unreachable or refused by its contract."""

    default_code = "E200"
    exit = 16


class MeshError(HmpError):
    """A mesh request is malformed, or a mesh cannot be built or matched."""

    default_code = "E300"


class SolverError(HmpError):
    """A solver failed, or the solver asked for cannot do what is asked."""

    default_code = "E400"
    exit = 15


class PipelineError(HmpError):
    """A step of a run, a checkpoint, a resume or an export failed."""

    default_code = "E500"


class CalibrationError(HmpError):
    """The calibration loop, its objective or its optimizer failed."""

    default_code = "E600"
    exit = 21


class DisplayError(HmpError):
    """A figure cannot be drawn."""

    default_code = "E700"


class StoreError(HmpError):
    """A run folder, a Zarr store, a table or the index cannot be read or written."""

    default_code = "E800"


class ResultsError(HmpError):
    """A result cannot be read back."""

    default_code = "E900"


class TerrainError(HmpError):
    """The terrain engine failed or cannot serve the request."""

    default_code = "E1000"
    exit = 15


class UnknownFieldError(ResultsError):
    """A field name is not in `FIELDS`. The store raises it, so it keeps a name."""

    default_code = "E901"

    def __init__(
        self,
        name: str,
        available: Iterable[str],
    ) -> None:
        """Build the refusal of a field name that is not registered.

        Parameters
        ----------
        name : str
            Field name that was asked for.
        available : Iterable[str]
            Registered field names, such as the keys of `fields.FIELDS`.
        """
        names = tuple(sorted(available))
        text = f"Field {name!r} is not registered."
        if names:
            text = f"{text} Available fields: {', '.join(names)}"
        super().__init__(text)
        self.name = name
        self.available = names


# %% codes
def exit_code_for(exc: BaseException) -> int:
    """The exit code of the command line for any exception.

    Parameters
    ----------
    exc : BaseException
        Any exception, of HydroModPy or not.

    Returns
    -------
    int
        Exit code of the command line.
    """
    if isinstance(exc, KeyboardInterrupt):
        return EXIT_CODES["interrupted"]
    if isinstance(exc, HmpError):
        return exc.exit_code
    if isinstance(exc, FileNotFoundError):
        return EXIT_CODES["not_found"]
    if isinstance(exc, FileExistsError):
        return EXIT_CODES["write_conflict"]
    return EXIT_CODES["generic"]


def error_code(exc: BaseException) -> str:
    """The code a failure prints, `HMPY.Exxx`. A bug that is not ours is `HMPY.E000`.

    Parameters
    ----------
    exc : BaseException
        Any exception, of HydroModPy or not.

    Returns
    -------
    str
        Code with its prefix, such as `HMPY.E000`.
    """
    if isinstance(exc, HmpError):
        return f"{PREFIX}{exc.code}"
    if isinstance(exc, FileNotFoundError):
        return f"{PREFIX}E002"
    if isinstance(exc, FileExistsError):
        return f"{PREFIX}E804"
    return f"{PREFIX}E000"


EXIT_CODES: dict[str, int] = {
    "ok": 0,
    "generic": 1,
    "usage": 2,
    "not_found": 10,
    "schema_mismatch": 11,
    "write_conflict": 12,
    "read_only": 13,
    "config": 14,
    "solver": 15,
    "data": 16,
    "calibration": 21,
    "cases_failed": 23,
    "interrupted": 130,
}
"""What a script reads from the command line. 17 to 20 and 22 had a meaning in former versions,
no new failure takes them."""

EXIT_OF_CODE: dict[str, int] = {
    "E511": EXIT_CODES["cases_failed"],
    "E803": EXIT_CODES["read_only"],
    "E804": EXIT_CODES["write_conflict"],
    "E824": EXIT_CODES["schema_mismatch"],
}

CODES: dict[str, tuple[type[HmpError], str]] = {
    "E000": (HmpError, "A failure with no category of its own, a bug of HydroModPy"),
    "E001": (UsageError, "The command asks for something it cannot do as written"),
    "E002": (NotFoundError, "What the command names is not there"),
    "E100": (ConfigError, "Configuration loading, validation or resolution failure"),
    "E101": (ConfigError, "The configuration document failed validation"),
    "E102": (ConfigError, "A required configuration section or key is missing"),
    "E107": (ConfigError, "A call stepped outside the hosts or roots its bounds allow"),
    "E108": (ConfigError, "A credentials file is absent, misplaced or has a bad block"),
    "E200": (DataError, "Input data loading, validation or provenance failure"),
    "E201": (DataError, "A dataset does not satisfy its declared contract"),
    "E202": (DataError, "Local cache corruption or inconsistency"),
    "E203": (DataError, "Cache hit with an invalid fingerprint or an unreadable payload"),
    "E204": (DataError, "A remote data source refused or returned invalid data"),
    "E205": (DataError, "HTTP 5xx, 429 or timeout while fetching a remote dataset"),
    "E206": (DataError, "A required climatic or hydrometric forcing is absent for the period"),
    "E207": (DataError, "A fetch request is malformed, before any source serves it"),
    "E208": (DataError, "The selected data source does not serve the requested option"),
    "E209": (DataError, "What a source returned does not satisfy what it declared"),
    "E210": (DataError, "A frozen run asked the cache for something the lockfile does not pin"),
    "E211": (NotFoundError, "A file the job request names is not on disk"),
    "E300": (MeshError, "Mesh generation or consistency failure"),
    "E301": (MeshError, "The mesh generator failed to produce a valid mesh"),
    "E302": (MeshError, "Two meshes expected to be congruent are not"),
    "E303": (MeshError, "A mesh request or an engine name is malformed"),
    "E400": (SolverError, "Solver execution failure"),
    "E401": (SolverError, "The solver reported non-convergence"),
    "E402": (SolverError, "The solver exceeded the wall-clock budget"),
    "E403": (SolverError, "The solver binary is missing, unreadable or crashed before output"),
    "E405": (SolverError, "Invalid or inconsistent package data passed to the solver"),
    "E406": (SolverError, "The solver runtime environment (PATH, licences) is misconfigured"),
    "E407": (SolverError, "The requested capability is not implemented by the selected solver"),
    "E500": (PipelineError, "Pipeline orchestration failure"),
    "E504": (PipelineError, "The run cannot be taken again or replayed as asked"),
    "E507": (PipelineError, "Another process holds the run or the project"),
    "E511": (PipelineError, "One or more cases of a launch failed, every case wrote its outcome"),
    "E600": (CalibrationError, "Calibration loop failure"),
    "E601": (CalibrationError, "Objective function evaluation failure"),
    "E602": (CalibrationError, "The optimizer raised an unrecoverable error"),
    "E603": (CalibrationError, "The search ran, and its result cannot carry the width asked"),
    "E700": (DisplayError, "Figure rendering failure"),
    "E701": (DisplayError, "The requested figure name is not registered"),
    "E702": (DisplayError, "Plotting backend failure"),
    "E800": (StoreError, "Run folder or Zarr storage failure"),
    "E803": (StoreError, "The query would write, the tables are read only"),
    "E804": (StoreError, "Something is already there, or another process holds it"),
    "E823": (NotFoundError, "A project root or its project.toml is missing"),
    "E824": (StoreError, "A stored document carries no version, or one this code cannot read"),
    "E900": (ResultsError, "Results or postprocessing failure"),
    "E901": (ResultsError, "The requested field name is not registered in FIELDS"),
    "E1000": (TerrainError, "Terrain engine failure"),
    "E1001": (TerrainError, "The terrain engine does not implement the requested option"),
    "E1002": (TerrainError, "A terrain product does not satisfy what its user needs"),
    "E1003": (TerrainError, "A terrain request is malformed, before any engine serves it"),
    "E1004": (TerrainError, "An outlet delineated nothing at all"),
}
