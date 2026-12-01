"""The checks block of a run record, with its schema id.

It seals facts, flattens them to the declared columns and refuses a block of
another schema.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from hydromodpy.results.record.checks import CHECKS_SCHEMA, Checks


def test_schema_id() -> None:
    assert CHECKS_SCHEMA == "hydromodpy.checks.v2"
    assert Checks().schema_ == CHECKS_SCHEMA
    assert Checks.model_validate({"schema": CHECKS_SCHEMA}).schema_ == CHECKS_SCHEMA
    assert "validities" in Checks.model_json_schema()["properties"]


def test_refusals() -> None:
    with pytest.raises(ValidationError, match="hydromodpy.checks.v1"):
        Checks.model_validate({"schema": "hydromodpy.checks.v1"})


COMPUTED = {
    "factor": 1.127,
    "source": "computed",
    "station": "J301433001",
    "window_start": "2010-01-01",
    "window_end": "2020-12-31",
    "n_days": 4018,
    "gauge_mm_per_year": 563.0,
    "forcing_mm_per_year": 500.0,
}
WRITTEN = {"factor": 1.12, "source": "written"}


@pytest.mark.parametrize("closure", [COMPUTED, WRITTEN], ids=["computed", "written"])
def test_a_volume_closure_round_trips_and_flattens(closure: dict) -> None:
    from hydromodpy.core.config_kit.stored import dump_stored, read_stored

    checks = Checks.model_validate({"volume_closure": closure})

    again = read_stored(Checks, dump_stored(checks))
    row = checks.flatten()

    assert again == checks
    assert again.volume_closure.source == closure["source"]
    assert row["volume_closure_factor"] == closure["factor"]
    assert row["volume_closure_source"] == closure["source"]


def test_a_run_without_a_closure_has_no_block_and_empty_columns() -> None:
    checks = Checks()

    row = checks.flatten()

    assert checks.volume_closure is None
    assert row["volume_closure_factor"] is None
    assert row["volume_closure_source"] is None


def test_the_flat_columns_are_the_declared_columns() -> None:
    from hydromodpy.results.storage.parquet_schemas import CHECK_COLUMNS

    assert tuple(Checks().flatten()) == CHECK_COLUMNS


def test_a_volume_closure_refuses_a_factor_that_is_not_positive() -> None:
    with pytest.raises(ValidationError):
        Checks.model_validate({"volume_closure": {"factor": 0.0, "source": "written"}})


def test_a_later_word_of_source_reads_from_a_stored_document_only() -> None:
    from hydromodpy.core.config_kit.stored import read_stored

    document = {"volume_closure": {"factor": 1.1, "source": "fitted"}}

    assert read_stored(Checks, document).volume_closure.source == "fitted"
    with pytest.raises(ValidationError, match="not one of computed, written"):
        Checks.model_validate(document)
