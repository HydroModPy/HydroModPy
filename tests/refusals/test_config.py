"""Config refusals: one input per row, its error class, its code and the start of its sentence."""

from __future__ import annotations

import pytest

from hydromodpy.config.load import load
from hydromodpy.errors import ConfigError

# (project text, --set values, code, start of the sentence after "HMPY.<code>: ").
# A "{path}" in the start is the project file.
ROWS = [
    pytest.param("a = ", (), "E101", "{path} is not valid TOML", id="toml_does_not_parse"),
    pytest.param("[site]\nbogus = 1\n", (), "E101", "site.bogus: Extra inputs", id="unknown_key"),
    pytest.param(
        "[flow]\nflow_regime = 'banana'\n",
        (),
        "E101",
        "flow.flow_regime: Input should be 'steady' or 'transient'",
        id="bad_literal",
    ),
    pytest.param(
        "[mesh]\nengine = 3\n",
        (),
        "E101",
        "mesh.engine: Input should be a valid string",
        id="bad_type",
    ),
    pytest.param("", ("flow.x",), "E101", "--set 'flow.x' has no '='", id="set_without_equal"),
    pytest.param(
        "", ("site.bogus=1",), "E101", "site.bogus: Extra inputs", id="set_of_an_unknown_key"
    ),
]


@pytest.mark.parametrize(("text", "sets", "code", "start"), ROWS)
def test_a_refused_project(scratch, text, sets, code, start):
    path = scratch / "project.toml"
    path.write_text(text)
    with pytest.raises(ConfigError) as raised:
        load(path, sets=sets)
    assert raised.value.code == code
    assert str(raised.value).startswith(f"HMPY.{code}: " + start.format(path=path))
    assert raised.value.exit_code == 14


def test_a_missing_project_file(scratch):
    path = scratch / "none.toml"
    with pytest.raises(ConfigError) as raised:
        load(path)
    assert raised.value.code == "E102"
    assert str(raised.value).startswith(f"HMPY.E102: no project file at {path}")


def test_a_missing_overlay(scratch):
    path = scratch / "project.toml"
    path.write_text("")
    with pytest.raises(ConfigError, match="HMPY.E102: no project file at .*over.toml"):
        load(path, overlays=(scratch / "over.toml",))


def test_a_refusal_is_one_line(scratch):
    path = scratch / "project.toml"
    path.write_text("[site]\nbogus = 1\n[mesh]\nengine = 3\n")
    with pytest.raises(ConfigError) as raised:
        load(path)
    assert "\n" not in str(raised.value)
    assert "mesh.engine" in str(raised.value)  # the first errors of each key are listed


def test_an_overlay_cannot_hide_a_bad_key(scratch):
    base = scratch / "project.toml"
    base.write_text("[site]\nname = 'a'\n")
    over = scratch / "over.toml"
    over.write_text("[site]\nbogus = 1\n")
    with pytest.raises(ConfigError, match="site.bogus"):
        load(base, overlays=(over,))
