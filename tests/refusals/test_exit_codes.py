"""The exit codes of `errors.py` against the old classes, one row per old class.

Each class of the former command line maps to the category, or to the code, that gives the
exit code it had. The failures of the persistent index (17 to 20 and 22) went with the index:
no new failure takes these numbers.
"""

from __future__ import annotations

import pytest

from hydromodpy.errors import (
    EXIT_CODES,
    EXIT_OF_CODE,
    CalibrationError,
    ConfigError,
    DataError,
    HmpError,
    Interrupted,
    MeshError,
    NotFoundError,
    PipelineError,
    ResultsError,
    SolverError,
    StoreError,
    TerrainError,
    UsageError,
    error_code,
    exit_code_for,
)

GENERIC = [
    "BackendError",
    "CatalogError",
    "CheckpointError",
    "DisplayError",
    "ExportError",
    "ExtractError",
    "FigureNotFoundError",
    "HydroModPyError",
    "IncompatibleMeshError",
    "JournalError",
    "LedgerError",
    "MeshError",
    "MeshGenerationError",
    "MeshRequestError",
    "OldNameError",
    "PipelineError",
    "ResumeError",
    "ResumeIntegrityError",
    "StorageError",
    "UnknownFieldError",
    "WorkflowDAGCycleError",
    "WorkspaceLockedError",
    "ZarrStoreError",
    "ResultsError",
]

CASES: list[tuple[str, BaseException, int]] = []
for old in GENERIC:
    CASES.append((old, HmpError("a failure with no category"), 1))
for old in ("CommandUsageError", "JobUsageError"):
    CASES.append((old, UsageError("bad usage"), 2))
for old in ("NothingThereError", "JobInputNotFoundError"):
    CASES.append((old, NotFoundError("not there"), 10))
CASES.append(("SchemaVersionMismatchError", StoreError("too new", code="E824"), 11))
CASES.append(("WriteConflictError", StoreError("taken", code="E804"), 12))
CASES.append(("ReadOnlyError", StoreError("read only", code="E803"), 13))
for old in (
    "BoundsError",
    "ConfigError",
    "ConfigMissingError",
    "ConfigValidationError",
    "CredentialsError",
    "FrozenConfigError",
    "ImplicitInferenceError",
    "SchemaVersionTooNewError",
    "UnitAliasConflict",
):
    code = "E107" if old == "BoundsError" else "E100"
    CASES.append((old, ConfigError("bad config", code=code), 14))
for old in (
    "SolverBinaryError",
    "SolverDivergedError",
    "SolverEnvironmentError",
    "SolverError",
    "SolverInputError",
    "SolverMassBalanceError",
    "SolverTimeoutError",
    "IncompatibleCapabilitiesError",
    "ObservableNotAvailableError",
):
    CASES.append((old, SolverError("the solver failed"), 15))
for old in (
    "EmptyCatchmentError",
    "TerrainCapabilityError",
    "TerrainError",
    "TerrainProductError",
    "TerrainRequestError",
):
    CASES.append((old, TerrainError("the terrain failed"), 15))
for old in (
    "CacheCorruptionError",
    "DataCacheError",
    "DataCapabilityError",
    "DataContractViolation",
    "DataError",
    "DataProductError",
    "DataRequestError",
    "DataSourceError",
    "FrozenDataError",
    "MissingForcingError",
    "NetworkError",
):
    CASES.append((old, DataError("bad data"), 16))
CASES.append(("CalibrationError", CalibrationError("the calibration failed"), 21))
CASES.append(("ObjectiveError", CalibrationError("the objective failed"), 21))
CASES.append(("OptimizerError", CalibrationError("the optimizer failed"), 21))
CASES.append(("UncertaintyNotAvailableError", CalibrationError("no uncertainty"), 21))
CASES.append(("FailedCasesError", PipelineError("cases failed", code="E511"), 23))
CASES.append(("EXIT_SIGINT", Interrupted("stopped"), 130))
CASES.append(("KeyboardInterrupt", KeyboardInterrupt(), 130))


@pytest.mark.parametrize(("old", "error", "expected"), CASES, ids=[old for old, _, _ in CASES])
def test_the_old_class_keeps_its_exit_code(old, error, expected):
    assert exit_code_for(error) == expected


def test_the_numbers_are_the_old_ones_less_the_index_ones():
    assert set(EXIT_CODES.values()) == {0, 1, 2, 10, 11, 12, 13, 14, 15, 16, 21, 23, 130}
    assert set(EXIT_OF_CODE.values()) <= set(EXIT_CODES.values())


def test_the_error_code_is_the_stable_one():
    assert error_code(ConfigError("bad", code="E100")) == "HMPY.E100"
    assert error_code(NotFoundError("gone")) == "HMPY.E002"
    assert error_code(KeyboardInterrupt()) == "HMPY.E000"
    assert error_code(Interrupted("stop")) == "HMPY.E000"
