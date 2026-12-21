"""Errors of HydroModPy: fourteen categories, one stable code per refusal.

A refusal is `raise ConfigError("unknown key x", code="E104")`. The category says who
has to act, the code says what is wrong, and `CODES` lists every code with its meaning.
A code that is not in `CODES`, or that belongs to another category, is refused. The
message of an error is one line, `HMPY.E104: unknown key x`. The command line reads
`exit_code_for` and `error_code`.

The v2 had 135 classes for 79 codes. A caller that needs one precise case reads
`err.code`, it does not catch a class.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, ClassVar, Self

PREFIX = "HMPY."


def _restore(cls: type, args: tuple[Any, ...], state: dict[str, Any]) -> Any:
    """Rebuild an error in another process, with its code and its context."""
    error = cls.__new__(cls)
    error.args = args
    error.__dict__.update(state)
    return error


class HmpError(Exception):
    """Base of every error of HydroModPy, and the category of a failure with no other."""

    default_code: ClassVar[str] = "E000"
    exit: ClassVar[int] = 1

    def __init__(
        self,
        message: str = "",
        *,
        code: str | None = None,
        sim_id: str | None = None,
        run_id: str | None = None,
        details: Iterable[Mapping[str, Any]] = (),
        cause: BaseException | None = None,
    ) -> None:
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
        self.sim_id = sim_id
        self.run_id = run_id
        self.details: tuple[dict[str, Any], ...] = tuple(dict(d) for d in details)
        self.cause = cause

    def __str__(self) -> str:
        line = " ".join(self.message.split())
        return f"{PREFIX}{self.code}: {line}" if line else f"{PREFIX}{self.code}"

    def __reduce__(self) -> tuple[Any, ...]:
        return (_restore, (type(self), self.args, self.__dict__))

    @property
    def exit_code(self) -> int:
        """The exit code of the command line for this failure."""
        return EXIT_OF_CODE.get(self.code, self.exit)

    def in_run(self, *, sim_id: str | None = None, run_id: str | None = None) -> Self:
        """Say which simulation and run the error belongs to, and return it.

        The pipeline calls this before it raises again. An id already set stays.
        """
        self.sim_id = self.sim_id or sim_id
        self.run_id = self.run_id or run_id
        return self

    def to_dict(self) -> dict[str, Any]:
        """The failure as a plain dict, for a server or a log."""
        payload: dict[str, Any] = {
            "code": f"{PREFIX}{self.code}",
            "title": CODES[self.code][1],
            "detail": self.message,
        }
        if self.sim_id is not None:
            payload["sim_id"] = self.sim_id
        if self.run_id is not None:
            payload["run_id"] = self.run_id
        if self.details:
            payload["details"] = [dict(d) for d in self.details]
        return payload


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


class Interrupted(HmpError):
    """The run was stopped by the user or by a stop flag."""

    exit = 130


class UnknownFieldError(ResultsError):
    """A field name is not in `FIELDS`. The store raises it, so it keeps a name."""

    default_code = "E901"

    def __init__(
        self,
        name: str,
        available: Iterable[str],
        *,
        sim_id: str | None = None,
        run_id: str | None = None,
    ) -> None:
        names = tuple(sorted(available))
        text = f"Field {name!r} is not registered."
        if names:
            text = f"{text} Available fields: {', '.join(names)}"
        super().__init__(text, sim_id=sim_id, run_id=run_id)
        self.name = name
        self.available = names


def step_error(
    step_name: str,
    cause: BaseException,
    *,
    sim_id: str | None = None,
    run_id: str | None = None,
) -> PipelineError:
    """The error of a step that raised. It takes the exit code and the code of its cause."""
    message = f"step {step_name!r} failed: {type(cause).__name__}: {cause}"
    return PipelineError(message, code="E501", sim_id=sim_id, run_id=run_id, cause=cause)


def exit_code_for(exc: BaseException) -> int:
    """The exit code of the command line for any exception."""
    if isinstance(exc, KeyboardInterrupt):
        return EXIT_CODES["interrupted"]
    if isinstance(exc, HmpError):
        if exc.code == "E501" and exc.cause is not None:
            return exit_code_for(exc.cause)
        return exc.exit_code
    if isinstance(exc, FileNotFoundError):
        return EXIT_CODES["not_found"]
    if isinstance(exc, FileExistsError):
        return EXIT_CODES["write_conflict"]
    return EXIT_CODES["generic"]


def error_code(exc: BaseException) -> str:
    """The code a failure prints, `HMPY.Exxx`. A bug that is not ours is `HMPY.E000`."""
    if isinstance(exc, HmpError):
        if exc.code == "E501" and exc.cause is not None:
            return error_code(exc.cause)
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
    "cross_projects": 17,
    "backup_failed": 18,
    "migration_failed": 19,
    "ambiguous_reference": 20,
    "calibration": 21,
    "catalog_unreadable": 22,
    "cases_failed": 23,
    "interrupted": 130,
}

EXIT_OF_CODE: dict[str, int] = {
    "E511": EXIT_CODES["cases_failed"],
    "E803": EXIT_CODES["read_only"],
    "E804": EXIT_CODES["write_conflict"],
    "E805": EXIT_CODES["cross_projects"],
    "E806": EXIT_CODES["backup_failed"],
    "E807": EXIT_CODES["migration_failed"],
    "E808": EXIT_CODES["catalog_unreadable"],
    "E809": EXIT_CODES["write_conflict"],
    "E824": EXIT_CODES["schema_mismatch"],
}

CODES: dict[str, tuple[type[HmpError], str]] = {
    "E000": (HmpError, "A failure with no category of its own, a bug of HydroModPy"),
    "E001": (UsageError, "The command asks for something it cannot do as written"),
    "E002": (NotFoundError, "What the command names is not there"),
    "E003": (HmpError, "A public name left before the first stable version, with no alias"),
    "E100": (ConfigError, "Configuration loading, validation or resolution failure"),
    "E101": (ConfigError, "The configuration document failed validation"),
    "E102": (ConfigError, "A required configuration section or key is missing"),
    "E103": (ConfigError, "Data inference triggered a type not allowed in strict mode"),
    "E104": (ConfigError, "The schema version is newer than the installed HydroModPy"),
    "E105": (ConfigError, "A unit alias is registered twice or conflicts"),
    "E106": (ConfigError, "A frozen copy of a configuration was asked to change"),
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
    "E404": (SolverError, "The mass balance residual exceeds the acceptance threshold"),
    "E405": (SolverError, "Invalid or inconsistent package data passed to the solver"),
    "E406": (SolverError, "The solver runtime environment (PATH, licences) is misconfigured"),
    "E407": (SolverError, "The requested capability is not implemented by the selected solver"),
    "E408": (SolverError, "The solver cannot produce the requested observable for this run"),
    "E500": (PipelineError, "Pipeline orchestration failure"),
    "E501": (PipelineError, "A pipeline step raised an unrecoverable error"),
    "E502": (PipelineError, "Checkpoint read or write failure"),
    "E503": (PipelineError, "Run history corruption or write conflict"),
    "E504": (PipelineError, "The pipeline cannot resume, checkpoint incompatible or config drift"),
    "E505": (PipelineError, "Result extraction failed after a successful solver run"),
    "E506": (PipelineError, "An exporter failed to serialize results"),
    "E507": (PipelineError, "A concurrent process holds the workspace lock"),
    "E508": (PipelineError, "Journal write or read inconsistency"),
    "E509": (PipelineError, "A completed-step artifact failed integrity verification on resume"),
    "E510": (PipelineError, "The workflow declaration contains a dependency cycle"),
    "E511": (PipelineError, "One or more cases of a launch failed, every case wrote its outcome"),
    "E600": (CalibrationError, "Calibration loop failure"),
    "E601": (CalibrationError, "Objective function evaluation failure"),
    "E602": (CalibrationError, "The optimizer raised an unrecoverable error"),
    "E603": (CalibrationError, "The search ran, and its result cannot carry the width asked"),
    "E700": (DisplayError, "Figure rendering failure"),
    "E701": (DisplayError, "The requested figure name is not registered"),
    "E702": (DisplayError, "Plotting backend failure"),
    "E800": (StoreError, "Run folder, Zarr or index storage failure"),
    "E801": (StoreError, "DuckDB index failure"),
    "E802": (StoreError, "Zarr store read or write failure"),
    "E803": (StoreError, "A write was attempted against a read-only index"),
    "E804": (StoreError, "A concurrent writer holds the index and a write cannot proceed"),
    "E805": (StoreError, "An operation crossed project boundaries that must stay isolated"),
    "E806": (StoreError, "The pre-migration index backup could not be written"),
    "E807": (StoreError, "An index schema migration failed to apply"),
    "E808": (StoreError, "The index file exists but DuckDB could not open it"),
    "E809": (StoreError, "An imported run or project is already in the index"),
    "E821": (StoreError, "A field name is registered but absent from the run store"),
    "E822": (StoreError, "A sim_id does not exist in the index"),
    "E823": (NotFoundError, "A project root or its project.toml is missing"),
    "E824": (StoreError, "A stored document carries no version, or one this code cannot read"),
    "E825": (NotFoundError, "A run has no manifest.json, so it never completed"),
    "E900": (ResultsError, "Results or postprocessing failure"),
    "E901": (ResultsError, "The requested field name is not registered in FIELDS"),
    "E1000": (TerrainError, "Terrain engine failure"),
    "E1001": (TerrainError, "The terrain engine does not implement the requested option"),
    "E1002": (TerrainError, "A terrain product does not satisfy what its user needs"),
    "E1003": (TerrainError, "A terrain request is malformed, before any engine serves it"),
    "E1004": (TerrainError, "An outlet delineated nothing at all"),
    "E1100": (UsageError, "The cluster job is not usable as the caller gave it"),
}
