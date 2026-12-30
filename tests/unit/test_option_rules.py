"""The levels of the keys, the ties between them, and what `explain` says of both."""

from __future__ import annotations

import jsonschema
import pytest
from pydantic import Field, ValidationError

from hydromodpy.config.explain import bounds_of, explain, form_of, moved_keys, unit_of
from hydromodpy.config.load import from_dict
from hydromodpy.options import (
    Numbers,
    Options,
    dev,
    expert,
    needs,
    needs_one,
    refuses,
    rises,
    rules_of,
    word_of,
)
from hydromodpy.units import Length


class Passes(Numbers):
    passes: int = dev(3, ge=1, description="Passes of the loop.")


class Table(Options):
    """A table with each kind of tie."""

    ties = (
        needs("breach", ("conditioning", "capped")),
        needs("outlet", "window", "buffer", why="the point is moved then widened"),
        needs_one("notch", "outlet", "polygon"),
        refuses("mirror", ("conditioning", "capped"), "polygon"),
        rises("low", "high"),
    )
    conditioning: str = "fill"
    breach: float | bool | None = None
    outlet: float | None = None
    window: Length | None = Field(None, gt=0)
    buffer: float | None = None
    notch: bool = False
    polygon: str | None = None
    mirror: bool = False
    low: float | None = expert(None, unit="m", unset="no limit", description="Low.")
    high: float | None = None
    loop: Passes = Passes()


CASES = [
    ({}, ""),
    ({"breach": 1}, 'breach needs conditioning = "capped"'),
    ({"breach": 1, "conditioning": "capped"}, ""),
    ({"breach": False}, ""),
    ({"outlet": 1, "window": 1}, "outlet needs window and buffer, the point is moved then widened"),
    ({"outlet": 1, "window": 1, "buffer": 1}, ""),
    ({"mirror": True}, ""),
    (
        {"mirror": True, "polygon": "a"},
        'mirror does not go with conditioning = "capped" or polygon',
    ),
    ({"mirror": False, "polygon": "a"}, ""),
    ({"notch": True}, "notch needs outlet or polygon"),
    ({"notch": True, "polygon": "a"}, ""),
]


@pytest.mark.parametrize(("given", "said"), CASES)
def test_a_tie_is_checked_and_its_sentence_is_the_refusal(given, said):
    if not said:
        assert Table(**given)
        return
    with pytest.raises(ValidationError) as refused:
        Table(**given)
    assert said in str(refused.value)
    assert said in [rule.text for rule in rules_of(Table)]


@pytest.mark.parametrize(("given", "said"), CASES)
def test_the_json_schema_refuses_the_same_tables(given, said):
    check = jsonschema.Draft202012Validator(Table.model_json_schema())
    assert check.is_valid(given) == (not said)


@pytest.mark.parametrize(("high", "fine"), [(3.0, True), (2.0, False), (1.0, False), (None, True)])
def test_values_that_rise(high, fine):
    if fine:
        assert Table(low=2.0, high=high)
        return
    with pytest.raises(ValidationError, match="low < high"):
        Table(low=2.0, high=high)


def test_a_table_of_numbers_never_changes():
    with pytest.raises(ValidationError):
        Passes().passes = 4
    assert hash(Passes()) == hash(Passes(passes=3))


def test_the_words_of_a_key():
    fields = Table.model_fields
    assert [word_of(fields[k], "level") for k in ("low", "high")] == ["expert", "user"]
    assert (word_of(fields["low"], "unset"), unit_of(fields["low"])) == ("no limit", "m")
    assert (unit_of(fields["window"]), bounds_of(fields["window"])) == ("m", "> 0")
    assert form_of(fields["window"].annotation) == "number or text with a unit"
    assert form_of(fields["loop"].annotation) == "table"


def test_explain_says_the_level_the_rules_and_a_line_to_write():
    said = explain("run.storage.mantissa_bits")
    assert (said["level"], said["example"]) == ("expert", "mantissa_bits = 16")
    assert "chunk_bytes" in explain("run.storage")["dev_keys"]
    assert "write at most one of time, period" in explain("export.time")["rules"]
    assert any("[run] chunk" in rule for rule in explain("run")["rules"])


def test_the_expert_keys_that_moved_are_named(small_tables):
    project = from_dict(small_tables | {"run": {"storage": {"mantissa_bits": 12}, "name": "a"}})
    assert moved_keys(project) == {"run.storage.mantissa_bits": "12 (expert)"}


@pytest.fixture
def small_tables() -> dict:
    site = {"size": [100, 100], "cells": [5, 5], "shape": "linear"}
    return {
        "site": {"crs": "EPSG:2154", "synthetic": site},
        "model": {"thickness": 10.0, "K": 1e-5, "drain": True},
    }


@pytest.mark.parametrize("key", ["calibration.targets.any", "model.lakes.pond"])
def test_explain_describes_one_entry_of_a_table_by_name(key):
    assert explain(key)["description"]
