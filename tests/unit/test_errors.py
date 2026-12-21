"""Errors: the 80 codes of the v2, their category, their exit code and their message."""

from __future__ import annotations

import pickle

import pytest

from hydromodpy import errors
from hydromodpy.errors import (
    CODES,
    EXIT_CODES,
    ConfigError,
    DataError,
    HmpError,
    Interrupted,
    NotFoundError,
    PipelineError,
    ResultsError,
    StoreError,
    UnknownFieldError,
    error_code,
    exit_code_for,
    step_error,
)

# (code, target category, exit code). The exit code is the v2 one: `cli/exit_codes.py`
# EXIT_CODE_OF of the category of the class that carried the code. E000 is the base class
# of the v2, the 79 others are the codes of `core/exceptions.py` and `results/errors.py`.
V2_CODES = [
    ("E000", "HmpError", 1),  # HydroModPyError
    ("E001", "UsageError", 2),  # CommandUsageError
    ("E002", "NotFoundError", 10),  # NothingThereError
    ("E003", "HmpError", 1),  # OldNameError
    ("E100", "ConfigError", 14),  # ConfigError
    ("E101", "ConfigError", 14),  # ConfigValidationError
    ("E102", "ConfigError", 14),  # ConfigMissingError
    ("E103", "ConfigError", 14),  # ImplicitInferenceError
    ("E104", "ConfigError", 14),  # SchemaVersionTooNewError
    ("E105", "ConfigError", 14),  # UnitAliasConflict
    ("E106", "ConfigError", 14),  # FrozenConfigError
    ("E107", "ConfigError", 14),  # BoundsError
    ("E108", "ConfigError", 14),  # CredentialsError
    ("E200", "DataError", 16),  # DataError
    ("E201", "DataError", 16),  # DataContractViolation
    ("E202", "DataError", 16),  # DataCacheError
    ("E203", "DataError", 16),  # CacheCorruptionError
    ("E204", "DataError", 16),  # DataSourceError
    ("E205", "DataError", 16),  # NetworkError
    ("E206", "DataError", 16),  # MissingForcingError
    ("E207", "DataError", 16),  # DataRequestError
    ("E208", "DataError", 16),  # DataCapabilityError
    ("E209", "DataError", 16),  # DataProductError
    ("E210", "DataError", 16),  # FrozenDataError
    ("E211", "NotFoundError", 10),  # JobInputNotFoundError
    ("E300", "MeshError", 1),  # MeshError
    ("E301", "MeshError", 1),  # MeshGenerationError
    ("E302", "MeshError", 1),  # IncompatibleMeshError
    ("E303", "MeshError", 1),  # MeshRequestError
    ("E400", "SolverError", 15),  # SolverError
    ("E401", "SolverError", 15),  # SolverDivergedError
    ("E402", "SolverError", 15),  # SolverTimeoutError
    ("E403", "SolverError", 15),  # SolverBinaryError
    ("E404", "SolverError", 15),  # SolverMassBalanceError
    ("E405", "SolverError", 15),  # SolverInputError
    ("E406", "SolverError", 15),  # SolverEnvironmentError
    ("E407", "SolverError", 15),  # IncompatibleCapabilitiesError
    ("E408", "SolverError", 15),  # ObservableNotAvailableError
    ("E500", "PipelineError", 1),  # PipelineError
    ("E501", "PipelineError", 1),  # StepError
    ("E502", "PipelineError", 1),  # CheckpointError
    ("E503", "PipelineError", 1),  # LedgerError
    ("E504", "PipelineError", 1),  # ResumeError
    ("E505", "PipelineError", 1),  # ExtractError
    ("E506", "PipelineError", 1),  # ExportError
    ("E507", "PipelineError", 1),  # WorkspaceLockedError
    ("E508", "PipelineError", 1),  # JournalError
    ("E509", "PipelineError", 1),  # ResumeIntegrityError
    ("E510", "PipelineError", 1),  # WorkflowDAGCycleError
    ("E511", "PipelineError", 23),  # FailedCasesError
    ("E600", "CalibrationError", 21),  # CalibrationError
    ("E601", "CalibrationError", 21),  # ObjectiveError
    ("E602", "CalibrationError", 21),  # OptimizerError
    ("E603", "CalibrationError", 21),  # UncertaintyNotAvailableError
    ("E700", "DisplayError", 1),  # DisplayError
    ("E701", "DisplayError", 1),  # FigureNotFoundError
    ("E702", "DisplayError", 1),  # BackendError
    ("E800", "StoreError", 1),  # StorageError
    ("E801", "StoreError", 1),  # CatalogError
    ("E802", "StoreError", 1),  # ZarrStoreError
    ("E803", "StoreError", 13),  # ReadOnlyError
    ("E804", "StoreError", 12),  # WriteConflictError
    ("E805", "StoreError", 17),  # CrossProjectsError
    ("E806", "StoreError", 18),  # BackupFailedError
    ("E807", "StoreError", 19),  # MigrationFailedError
    ("E808", "StoreError", 22),  # CatalogUnreadableError
    ("E809", "StoreError", 12),  # ImportConflictError
    ("E821", "StoreError", 1),  # FieldNotFoundError
    ("E822", "StoreError", 1),  # RunNotFoundError
    ("E823", "NotFoundError", 10),  # ProjectNotFoundError
    ("E824", "StoreError", 11),  # SchemaVersionMismatchError
    ("E825", "NotFoundError", 10),  # RunNotSealedError
    ("E900", "ResultsError", 1),  # ResultsError
    ("E901", "ResultsError", 1),  # UnknownFieldError
    ("E1000", "TerrainError", 15),  # TerrainError
    ("E1001", "TerrainError", 15),  # TerrainCapabilityError
    ("E1002", "TerrainError", 15),  # TerrainProductError
    ("E1003", "TerrainError", 15),  # TerrainRequestError
    ("E1004", "TerrainError", 15),  # EmptyCatchmentError
    ("E1100", "UsageError", 2),  # JobUsageError
]

# `cli/exit_codes.py` of the v2: EXIT_OK ... EXIT_SIGINT.
V2_EXIT_CODES = {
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


def test_the_codes_are_the_80_of_the_v2():
    assert len(V2_CODES) == 80
    assert set(CODES) == {row[0] for row in V2_CODES}


@pytest.mark.parametrize(("code", "category", "exit_code"), V2_CODES)
def test_a_code_has_its_category_its_exit_code_and_its_line(code, category, exit_code):
    klass = getattr(errors, category)
    error = klass("the thing is wrong", code=code)
    assert CODES[code][0] is klass
    assert CODES[code][1]
    assert str(error) == f"HMPY.{code}: the thing is wrong"
    assert error.code == code
    assert error.exit_code == exit_code
    assert exit_code_for(error) == exit_code
    assert error_code(error) == f"HMPY.{code}"


def test_the_exit_codes_are_the_v2_ones():
    assert EXIT_CODES == V2_EXIT_CODES


@pytest.mark.parametrize(
    ("klass", "default"),
    [
        (HmpError, "E000"),
        (errors.UsageError, "E001"),
        (NotFoundError, "E002"),
        (ConfigError, "E100"),
        (DataError, "E200"),
        (errors.MeshError, "E300"),
        (errors.SolverError, "E400"),
        (PipelineError, "E500"),
        (errors.CalibrationError, "E600"),
        (errors.DisplayError, "E700"),
        (StoreError, "E800"),
        (ResultsError, "E900"),
        (errors.TerrainError, "E1000"),
        (Interrupted, "E000"),
    ],
)
def test_a_category_raises_with_its_own_code_by_default(klass, default):
    error = klass("x")
    assert error.code == default
    assert str(error) == f"HMPY.{default}: x"


@pytest.mark.parametrize(
    ("klass", "code"),
    [
        (ConfigError, "E200"),  # a data code on a config error
        (ConfigError, "E999"),  # a code that does not exist
        (ConfigError, "HMPY.E104"),  # the prefix is not part of the code
        (ConfigError, "e104"),
        (HmpError, "E104"),  # the base class takes only its own codes
    ],
)
def test_a_code_of_another_category_or_unknown_is_refused(klass, code):
    with pytest.raises(ValueError, match="HMPY.E000"):
        klass("x", code=code)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (KeyboardInterrupt(), 130),
        (Interrupted("stop"), 130),
        (FileNotFoundError("a"), 10),  # outside our classes, `exit_code_for` of the v2
        (FileExistsError("a"), 12),
        (ValueError("a"), 1),
        (RuntimeError("a"), 1),
        (NotFoundError("a"), 10),
    ],
)
def test_exit_code_of_any_exception(exc, expected):
    assert exit_code_for(exc) == expected


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (FileNotFoundError("a"), "HMPY.E002"),
        (FileExistsError("a"), "HMPY.E804"),
        (ValueError("a"), "HMPY.E000"),
        (ConfigError("a", code="E104"), "HMPY.E104"),
    ],
)
def test_error_code_of_any_exception(exc, expected):
    assert error_code(exc) == expected


@pytest.mark.parametrize(
    ("cause", "exit_code", "code"),
    [
        (ConfigError("bad", code="E104"), 14, "HMPY.E104"),
        (StoreError("held", code="E804"), 12, "HMPY.E804"),
        (FileNotFoundError("gone"), 10, "HMPY.E002"),
        (ValueError("bug"), 1, "HMPY.E000"),
    ],
)
def test_a_step_error_takes_the_exit_code_and_the_code_of_its_cause(cause, exit_code, code):
    error = step_error("solve", cause, sim_id="s1", run_id="r1")
    assert error.code == "E501"
    assert str(error).startswith("HMPY.E501: step 'solve' failed: ")
    assert exit_code_for(error) == exit_code
    assert error_code(error) == code
    assert error.cause is cause


def test_an_error_carries_its_sim_id_and_run_id():
    error = ConfigError("x", code="E101", sim_id="sim", run_id="run")
    assert (error.sim_id, error.run_id) == ("sim", "run")
    assert error.to_dict() == {
        "code": "HMPY.E101",
        "title": CODES["E101"][1],
        "detail": "x",
        "sim_id": "sim",
        "run_id": "run",
    }


def test_in_run_fills_the_ids_and_keeps_the_ones_already_set():
    error = DataError("x", run_id="first").in_run(sim_id="sim", run_id="second")
    assert (error.sim_id, error.run_id) == ("sim", "first")


def test_the_message_is_one_line():
    assert str(ConfigError("a\n  b\tc", code="E100")) == "HMPY.E100: a b c"
    assert str(ConfigError("", code="E100")) == "HMPY.E100"


def test_details_are_kept_per_fault():
    error = ConfigError("two faults", code="E101", details=[{"pointer": "/a"}, {"pointer": "/b"}])
    assert error.to_dict()["details"] == [{"pointer": "/a"}, {"pointer": "/b"}]


def test_unknown_field_error_lists_the_fields_sorted():
    error = UnknownFieldError("heads", ["head", "budget"], sim_id="s")
    assert error.code == "E901"
    assert error.exit_code == 1
    assert isinstance(error, ResultsError)
    assert (
        str(error) == "HMPY.E901: Field 'heads' is not registered. Available fields: budget, head"
    )
    assert error.available == ("budget", "head")
    assert error.sim_id == "s"


def test_not_found_is_a_file_not_found_error():
    assert isinstance(NotFoundError("a"), FileNotFoundError)


@pytest.mark.parametrize(
    "error",
    [
        ConfigError("x", code="E104", sim_id="s", run_id="r"),
        StoreError("y", code="E808", details=[{"pointer": "/p"}]),
        UnknownFieldError("a", ["b"], run_id="r"),
        NotFoundError("z", code="E211"),
    ],
)
def test_an_error_survives_pickle_with_its_code_and_ids(error):
    copy = pickle.loads(pickle.dumps(error))
    assert type(copy) is type(error)
    assert str(copy) == str(error)
    assert copy.code == error.code
    assert (copy.sim_id, copy.run_id) == (error.sim_id, error.run_id)
    assert copy.details == error.details
