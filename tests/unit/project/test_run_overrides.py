"""An override of a run is a change of its configuration, by one vocabulary.

``simulate(K=...)``, ``Project.rerun(set=...)``, ``hmp catalog rerun --set`` and the
lineage of the seal all speak dotted paths, and the configuration takes them in one
place, validated. Before this, the keywords patched a ``Flow`` built on the side,
and a replay of the run went back to the value of the file.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hydromodpy.catchment.preprocess.geographic_config import GeographicConfig
from hydromodpy.config.hydromodpy_config import HydroModPyConfig
from hydromodpy.core.exceptions import ConfigError, ConfigValidationError
from hydromodpy.core.workspace.config import WorkspaceConfig
from hydromodpy.project.run_overrides import load_with_set, override_changes

K_PATH = "flow.param.K.field.value"


def _config(tmp_path: Path, *, domain: dict | None = None, unit: str = "m/s") -> HydroModPyConfig:
    return HydroModPyConfig(
        workflow={"mode": "simulation"},
        workspace=WorkspaceConfig(project_root=str(tmp_path), root=str(tmp_path)),
        geographic=GeographicConfig(source_mode="synthetic"),
        domain=domain or {"depth_model": {"kind": "constant_thickness", "thickness": 50.0}},
        flow={
            "param_list": ["K", "Sy"],
            "param": {
                "K": {"field": {"id": "K", "kind": "homogeneous", "value": 1e-4, "unit": unit}},
                "Sy": {"field": {"id": "Sy", "kind": "homogeneous", "value": 0.1}},
            },
        },
    )


@pytest.mark.parametrize(
    ("keyword", "value", "path"),
    [
        ("K", 2e-5, K_PATH),
        ("Sy", 0.2, "flow.param.Sy.field.value"),
        ("thickness", 70.0, "domain.depth_model.thickness"),
        ("first_clim", "first", "flow.sinks_sources.recharge.first_clim"),
    ],
)
def test_a_keyword_is_shorthand_for_its_path(
    tmp_path: Path, keyword: str, value: object, path: str
) -> None:
    assert override_changes(_config(tmp_path), {keyword: value}) == {path: value}


def test_an_unknown_keyword_names_what_this_project_offers(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"Unknown parameter 'porosity'.*K, Ss, Sy, first_clim"):
        override_changes(_config(tmp_path), {"porosity": 0.3})


def test_a_thickness_on_a_kind_that_has_none_says_so(tmp_path: Path) -> None:
    cfg = _config(
        tmp_path, domain={"depth_model": {"kind": "flat_substratum", "substratum_elevation": 10.0}}
    )
    with pytest.raises(ConfigError, match="'flat_substratum' has no thickness"):
        override_changes(cfg, {"thickness": 30.0})


def test_a_change_reaches_the_copy_and_leaves_the_declared_configuration_alone(
    tmp_path: Path,
) -> None:
    cfg = _config(tmp_path)
    changed = cfg.with_changes({"domain.depth_model.thickness": 99.0, K_PATH: 3e-5})

    assert changed.domain.depth_model.thickness == 99.0
    assert changed.flow.param["K"].field.value == pytest.approx(3e-5)
    assert changed.flow.param["K"].field.unit == "m/s"
    assert cfg.domain.depth_model.thickness == 50.0
    assert cfg.flow.param["K"].field.value == pytest.approx(1e-4)


def test_a_number_is_read_in_the_unit_the_file_declares(tmp_path: Path) -> None:
    changed = _config(tmp_path, unit="m/day").with_changes({K_PATH: 2.0})
    assert changed.flow.param["K"].field.unit == "m/day"
    assert changed.flow.param["K"].field.value == pytest.approx(2.0)


@pytest.mark.parametrize(
    ("changes", "name", "expected"),
    [
        ({"domain.depth_model.thickness": 20.0}, "thickness", 20.0),
        ({"domain.depth_model": {"thickness": 20.0}}, "thickness", 20.0),
        (
            {
                "domain.depth_model.thickness__delete": True,
                "domain.depth_model.kind": "flat_substratum",
                "domain.depth_model.substratum_elevation": 10.0,
            },
            "substratum_elevation",
            10.0,
        ),
        (
            {
                "domain.depth_model__delete": True,
                "domain.depth_model": {"kind": "flat_substratum", "substratum_elevation": 10.0},
            },
            "substratum_elevation",
            10.0,
        ),
    ],
    ids=["value", "table", "deleted key", "deleted table"],
)
def test_a_change_merges_as_an_overlay_does(
    tmp_path: Path, changes: dict, name: str, expected: float
) -> None:
    assert getattr(_config(tmp_path).with_changes(changes).domain.depth_model, name) == expected


def test_a_section_takes_a_directive(tmp_path: Path) -> None:
    changes = override_changes(_config(tmp_path), {"export__append": [], "mesh__delete": True})
    changed = _config(tmp_path).with_changes(changes)

    assert changed.mesh is None
    assert list(changed.export) == []


def test_a_directive_the_merge_cannot_apply_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="literal boolean true"):
        _config(tmp_path).with_changes({"domain.depth_model.thickness__delete": False})


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({K_PATH: -1.0}, "K"),
        ({"flow.param.K.field.nonsense": 1}, "nonsense"),
        ({"nosection.key": 1}, "nosection"),
    ],
)
def test_a_change_is_validated_as_a_whole_document(
    tmp_path: Path, changes: dict, message: str
) -> None:
    with pytest.raises(ConfigValidationError, match=message):
        _config(tmp_path).with_changes(changes)


def test_a_snapshot_takes_the_same_paths(tmp_path: Path) -> None:
    snapshot = {
        "workflow": {"mode": "simulation"},
        "geographic": {"source_mode": "synthetic"},
        "workspace": {"project_root": str(tmp_path)},
    }
    cfg = HydroModPyConfig.from_snapshot(snapshot, changes={"solver.drain_bed_thickness_m": 2.0})

    assert cfg.solver.drain_bed_thickness_m == pytest.approx(2.0)
    assert "solver" not in snapshot, "the snapshot of the caller is not touched"


ODD = ("[domain.depth_model]", "[domain.depth_model]\nodd = 1")
NO_ODD = {"domain.depth_model.odd__delete": True}
IN_M_PER_DAY = ('value = "1e-5 m/s"', 'value = "8.64 m/day"')


def _file(tmp_path: Path, *edits: tuple[str, str]) -> Path:
    from tests.unit.project._helpers import PROJECT_TOML

    text = PROJECT_TOML
    for old, new in edits:
        assert old in text
        text = text.replace(old, new, 1)
    path = tmp_path / "project.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_a_file_that_is_valid_only_with_its_set_loads(tmp_path: Path) -> None:
    path = _file(tmp_path, ODD)

    with pytest.raises(ConfigValidationError, match="odd"):
        load_with_set(path, None, {K_PATH: "3e-5 m/s"})
    cfg = load_with_set(path, None, {**NO_ODD, K_PATH: "3e-5 m/s", "simulation.name": "mine"})

    assert cfg.simulation.name == "mine"
    assert cfg.flow.param["K"].field.value == pytest.approx(3e-5)


def test_a_number_keeps_the_unit_of_the_file_or_is_refused(tmp_path: Path) -> None:
    field = load_with_set(_file(tmp_path, IN_M_PER_DAY), None, {K_PATH: 2.0}).flow.param["K"].field
    assert (field.value, field.unit) == (2.0, "m/day")

    broken = _file(tmp_path, IN_M_PER_DAY, ODD)
    with pytest.raises(ConfigError, match="a number and no unit, and the file writes '8.64 m/day'"):
        load_with_set(broken, None, {**NO_ODD, K_PATH: 2.0})
    with pytest.raises(ConfigError, match="a number and no unit"):
        load_with_set(broken, None, {**NO_ODD, "flow": {"param": {"K": {"field": {"value": 2}}}}})


def test_a_short_name_needs_a_file_that_is_valid_alone(tmp_path: Path) -> None:
    assert load_with_set(_file(tmp_path), None, {"K": 2e-5}).flow.param["K"].field.value == 2e-5
    with pytest.raises(ConfigValidationError, match="odd"):
        load_with_set(_file(tmp_path, ODD), None, {**NO_ODD, "K": 2e-5})


@pytest.mark.parametrize(
    "changes", [{"K": 3e-5}, {"thickness": 20.0}, {"mesh.engine": "regular"}], ids=str
)
def test_a_run_of_a_file_asks_what_its_project_asks(tmp_path: Path, changes: dict) -> None:
    from hydromodpy.config.loading import load
    from hydromodpy.core.config_kit.written import written_as_a_file

    path = _file(tmp_path)
    declared = load(path)
    of_the_project = declared.with_changes(override_changes(declared, changes))

    assert written_as_a_file(load_with_set(path, None, changes)) == written_as_a_file(
        of_the_project
    )
