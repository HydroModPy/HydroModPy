"""Registry plugins: the entry points of a fake group, the v2 rules of what is served."""

from __future__ import annotations

import warnings
from importlib import metadata
from types import MappingProxyType

import pytest

from hydromodpy import registry

GROUP = "solver"


def ep(name: str, value: str) -> metadata.EntryPoint:
    return metadata.EntryPoint(name=name, value=value, group=registry.PREFIX + GROUP)


@pytest.fixture
def declare(monkeypatch):
    """Make `importlib.metadata` list the given entry points for the group `hydromodpy.solver`."""

    def declare(*points: metadata.EntryPoint) -> None:
        def entry_points(*, group: str):
            return [p for p in points if p.group == group]

        monkeypatch.setattr(registry.metadata, "entry_points", entry_points)

    return declare


def test_a_plugin_is_served_under_its_entry_point_name(declare):
    declare(ep("mine", "os.path:join"))
    served, notes = registry.plugins(GROUP, {"modflow6": object()})
    assert list(served) == ["mine"]
    assert served["mine"].__name__ == "join"
    assert notes == []


def test_a_name_already_shipped_is_ignored(declare):
    declare(ep("modflow6", "os.path:join"))
    served, notes = registry.plugins(GROUP, {"modflow6": 1})
    assert served == {}
    assert [(n.name, n.reason) for n in notes] == [
        ("modflow6", "the name is already shipped by HydroModPy")
    ]


def test_two_plugins_with_one_name_are_both_dropped(declare):
    declare(ep("twin", "os.path:join"), ep("twin", "os.path:split"), ep("alone", "os.path:dirname"))
    served, notes = registry.plugins(GROUP, {})
    assert list(served) == ["alone"]
    assert [(n.name, n.reason) for n in notes] == [
        ("twin", "two plugins declare this name"),
        ("twin", "two plugins declare this name"),
    ]


@pytest.mark.parametrize(
    ("value", "error"),
    [
        ("no_such_module_xyz:thing", "ModuleNotFoundError"),
        ("os.path:no_such_name", "AttributeError"),
    ],
)
def test_a_plugin_that_fails_to_import_is_noted_and_never_raises(declare, value, error):
    declare(ep("broken", value))
    served, notes = registry.plugins(GROUP, {})
    assert served == {}
    assert notes[0].reason.startswith(f"import failed: {error}")


def test_entry_points_are_sorted_by_name(declare):
    declare(ep("b", "os.path:join"), ep("a", "os.path:join"))
    assert [e.name for e in registry.entry_points(GROUP)] == ["a", "b"]


def test_only_the_group_asked_for_is_read(declare):
    other = metadata.EntryPoint(name="x", value="os.path:join", group="hydromodpy.mesh.engine")
    declare(other)
    assert registry.plugins(GROUP, {})[0] == {}


def test_with_plugins_merges_and_freezes(declare):
    declare(ep("mine", "os.path:join"))
    merged = registry.with_plugins(GROUP, {"modflow6": 1})
    assert isinstance(merged, MappingProxyType)
    assert dict(merged) == {"modflow6": 1, "mine": merged["mine"]}
    with pytest.raises(TypeError):
        merged["x"] = 2  # type: ignore[index]


def test_with_plugins_warns_once_per_refused_plugin(declare):
    declare(ep("modflow6", "os.path:join"), ep("broken", "no_such_module_xyz:thing"))
    with pytest.warns(UserWarning) as caught:
        merged = registry.with_plugins(GROUP, {"modflow6": 1})
    texts = sorted(str(w.message) for w in caught)
    assert len(texts) == 2
    assert "plugin 'broken' of hydromodpy.solver" in texts[0]
    assert "plugin 'modflow6' of hydromodpy.solver" in texts[1]
    assert dict(merged) == {"modflow6": 1}


def test_with_plugins_without_plugin_is_silent(declare):
    declare()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert dict(registry.with_plugins(GROUP, {"a": 1})) == {"a": 1}


def test_freeze_copies_the_dict():
    source = {"a": 1}
    view = registry.freeze(source)
    source["b"] = 2
    assert dict(view) == {"a": 1}


def test_the_seven_groups_are_named():
    assert sorted(registry.GROUPS) == [
        "calibration.evaluator",
        "calibration.optimizer",
        "data.source",
        "export.format",
        "mesh.engine",
        "solver",
        "terrain.engine",
    ]
