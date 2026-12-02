"""A plain number given over a text keeps the unit the configuration keeps."""

from __future__ import annotations

from pathlib import Path

import pytest

from hydromodpy.config.hydromodpy_config import ROOT_CONFIG
from hydromodpy.config.loading import load, read_document
from hydromodpy.config.set_units import merged_with_set
from hydromodpy.core.config_kit.written import written_payload
from hydromodpy.project.api import check
from tests.unit.project._helpers import PROJECT_TOML

K = "flow.param.K.field.value"
STEP = "simulation.time.step_value"
TIME = """
[simulation.time]
start_datetime = "2000-01-01"
end_datetime = "2001-12-31"
step_value = "2 month"
"""


def _file(tmp_path: Path) -> Path:
    path = tmp_path / "project.toml"
    text = PROJECT_TOML.replace('value = "1e-5 m/s"', 'value = "8.64 m/day"')
    text = text.replace('thickness = "50.0 m"', 'thickness = "5000 cm"')
    path.write_text(text + TIME, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("changes", "written"),
    [
        ({K: 2.0}, "2.0 m/day"),
        ({K: 2}, "2 m/day"),
        ({K: "3 m/h"}, "3 m/h"),
        ({K: 2.0, "flow.param.K.field.unit": "m/s"}, 2.0),
        ({K: 2.0, "flow.param.K.field.unit__delete": True}, 2.0),
        ({"flow.param.K.field__delete": True, K: 2.0}, 2.0),
        ({"flow.param.K": {"field": {"value": 2.0}}}, "2.0 m/day"),
    ],
    ids=str,
)
def test_the_value_merged_over_a_text(tmp_path: Path, changes: dict, written: object) -> None:
    document = read_document(_file(tmp_path), root=ROOT_CONFIG)
    merged = merged_with_set(document, changes)

    assert merged["flow"]["param"]["K"]["field"]["value"] == written
    assert document["flow"]["param"]["K"]["field"]["value"] == "8.64 m/day"


@pytest.mark.parametrize(
    "changes",
    [{K: 2.0}, {STEP: 3}, {"domain.depth_model.thickness": 20.0}, {K: "3 m/day"}],
    ids=str,
)
def test_a_document_and_its_configuration_take_a_change_alike(
    tmp_path: Path, changes: dict
) -> None:
    path = _file(tmp_path)
    merged_first = load(path, changes=changes)

    assert written_payload(merged_first) == written_payload(load(path).with_changes(changes))
    document = read_document(path, root=ROOT_CONFIG)
    in_memory = load(document, tmp_path, changes=changes)
    assert in_memory.flow.param["K"].field == merged_first.flow.param["K"].field


def test_check_reads_the_number_in_the_unit_of_the_file(tmp_path: Path) -> None:
    # 2 m/s is refused as an impossible K, 2 m/day is an ordinary one.
    path = _file(tmp_path)

    def errors(value: object) -> list[str]:
        return [item.path for item in check(path, set={K: value}) if item.severity == "error"]

    assert errors(2.0) == errors("2 m/day")
