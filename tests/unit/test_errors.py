"""Errors: the registered codes, their category, their exit code and their message."""

from __future__ import annotations

import pickle

import pytest

from hydromodpy import errors
from hydromodpy.errors import (
    CODES,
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
)

# (code, category, exit code): the registry contract, one row per code.
CODE_ROWS = [
    ("E000", "HmpError", 1),
    ("E001", "UsageError", 2),
    ("E002", "NotFoundError", 10),
    ("E100", "ConfigError", 14),
    ("E101", "ConfigError", 14),
    ("E102", "ConfigError", 14),
    ("E107", "ConfigError", 14),
    ("E108", "ConfigError", 14),
    ("E200", "DataError", 16),
    ("E201", "DataError", 16),
    ("E202", "DataError", 16),
    ("E203", "DataError", 16),
    ("E204", "DataError", 16),
    ("E205", "DataError", 16),
    ("E206", "DataError", 16),
    ("E207", "DataError", 16),
    ("E208", "DataError", 16),
    ("E209", "DataError", 16),
    ("E210", "DataError", 16),
    ("E211", "NotFoundError", 10),
    ("E300", "MeshError", 1),
    ("E301", "MeshError", 1),
    ("E302", "MeshError", 1),
    ("E303", "MeshError", 1),
    ("E400", "SolverError", 15),
    ("E401", "SolverError", 15),
    ("E402", "SolverError", 15),
    ("E403", "SolverError", 15),
    ("E405", "SolverError", 15),
    ("E406", "SolverError", 15),
    ("E407", "SolverError", 15),
    ("E500", "PipelineError", 1),
    ("E504", "PipelineError", 1),
    ("E507", "PipelineError", 1),
    ("E511", "PipelineError", 23),
    ("E600", "CalibrationError", 21),
    ("E601", "CalibrationError", 21),
    ("E602", "CalibrationError", 21),
    ("E603", "CalibrationError", 21),
    ("E700", "DisplayError", 1),
    ("E701", "DisplayError", 1),
    ("E702", "DisplayError", 1),
    ("E800", "StoreError", 1),
    ("E803", "StoreError", 13),
    ("E804", "StoreError", 12),
    ("E823", "NotFoundError", 10),
    ("E824", "StoreError", 11),
    ("E900", "ResultsError", 1),
    ("E901", "ResultsError", 1),
    ("E1000", "TerrainError", 15),
    ("E1001", "TerrainError", 15),
    ("E1002", "TerrainError", 15),
    ("E1003", "TerrainError", 15),
    ("E1004", "TerrainError", 15),
]


def test_the_codes_are_the_registered_ones():
    assert set(CODES) == {row[0] for row in CODE_ROWS}


@pytest.mark.parametrize(("code", "category", "exit_code"), CODE_ROWS)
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
        (ConfigError, "HMPY.E101"),  # the prefix is not part of the code
        (ConfigError, "e101"),
        (HmpError, "E101"),  # the base class takes only its own codes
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
        (FileNotFoundError("a"), 10),  # outside our classes, a plain missing file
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
        (ConfigError("a", code="E101"), "HMPY.E101"),
    ],
)
def test_error_code_of_any_exception(exc, expected):
    assert error_code(exc) == expected


def test_the_message_is_one_line():
    assert str(ConfigError("a\n  b\tc", code="E100")) == "HMPY.E100: a b c"
    assert str(ConfigError("", code="E100")) == "HMPY.E100"


def test_unknown_field_error_lists_the_fields_sorted():
    error = UnknownFieldError("heads", ["head", "budget"])
    assert error.code == "E901"
    assert error.exit_code == 1
    assert isinstance(error, ResultsError)
    assert (
        str(error) == "HMPY.E901: Field 'heads' is not registered. Available fields: budget, head"
    )
    assert error.available == ("budget", "head")


def test_not_found_is_a_file_not_found_error():
    assert isinstance(NotFoundError("a"), FileNotFoundError)


@pytest.mark.parametrize(
    "error",
    [
        ConfigError("x", code="E101"),
        StoreError("y", code="E804"),
        UnknownFieldError("a", ["b"]),
        NotFoundError("z", code="E211"),
    ],
)
def test_an_error_survives_pickle_with_its_code(error):
    copy = pickle.loads(pickle.dumps(error))
    assert type(copy) is type(error)
    assert str(copy) == str(error)
    assert copy.code == error.code
    assert copy.__dict__ == error.__dict__
