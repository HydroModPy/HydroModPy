"""Config refusals: one input per row, its error class, its code and the start of its sentence."""

from __future__ import annotations

import pytest

from hydromodpy.config.load import load, read_assignments
from hydromodpy.errors import ConfigError

# (project text, --set values, code, start of the sentence after "HMPY.<code>: ").
# A "{path}" in the start is the project file. Each text but the first follows a synthetic site.
SITE = "[site.synthetic]\n"
ROWS = [
    pytest.param("", (), "E101", "site: Field required", id="no_site"),
    pytest.param(SITE + "a = ", (), "E101", "{path} is not valid TOML", id="toml_does_not_parse"),
    pytest.param(
        SITE + "[site]\nbogus = 1\n", (), "E101", "site.bogus: no such key", id="unknown_key"
    ),
    pytest.param(
        SITE + '[[data.dem.sources]]\nsource = "file"\npath = "a.tif"\npatth = 1\n',
        (),
        "E101",
        "data.dem.sources.0.patth: no such key, did you mean path?",
        id="unknown_key_of_a_list",
    ),
    pytest.param(
        SITE + "[model.wells.1]\nrate = 1\nrat = 1\n",
        (),
        "E101",
        "model.wells.1.rat: no such key, did you mean rate",
        id="unknown_key_of_a_table_named_by_a_number",
    ),
    pytest.param(
        SITE + '[site]\nconditioning = "banana"\n',
        (),
        "E101",
        "site.conditioning: Input should be 'fill', 'breach' or 'capped_breach'",
        id="bad_literal",
    ),
    pytest.param(
        SITE + "[mesh]\nengine = 3\n",
        (),
        "E101",
        "mesh.engine: Input should be a valid string",
        id="bad_type",
    ),
    pytest.param(
        SITE, ('run.chunk="-1 month"',), "E101", "run.chunk: step_value = '-1 month'", id="chunk"
    ),
    pytest.param(SITE, ('run.name="nul"',), "E101", "run.name: 'nul' is a device", id="device"),
    pytest.param(
        SITE, ('run.name="a."',), "E101", "run.name: 'a.' is not a folder name", id="last_dot"
    ),
    pytest.param(
        SITE,
        ('solver.time_limit="-5 s"',),
        "E101",
        "solver.time_limit: Input should be greater than 0",
        id="negative_time_limit",
    ),
    pytest.param(
        SITE, ('solver.time_limit="5"',), "E101", "solver.time_limit: write the unit", id="no_unit"
    ),
    pytest.param(
        SITE,
        ('transport={"../x"={solver="mt3dms"}}',),
        "E101",
        "transport.../x",
        id="transport_label_is_a_path",
    ),
    pytest.param(SITE, ("mesh.cell_size=0",), "E101", "mesh.cell_size: Input", id="no_cell"),
    pytest.param(
        SITE, ('mesh.rivers="-20 m"',), "E101", "mesh.rivers.cell_size: Input", id="river_cell"
    ),
    pytest.param(
        SITE,
        ("mesh.engine='voronoi'", "mesh.cell_size=50", "mesh.rivers.by_order={2=60}"),
        "E101",
        "mesh: rivers.by_order.2 (60 m) is larger",
        id="river_cell_by_order",
    ),
    pytest.param(SITE, ('model.recharge="0.001"',), "E101", "model.recharge: write the", id="rain"),
    pytest.param(SITE, ('run.name="m_v2"',), "E101", "run.name: m_v2 ends like", id="version"),
    pytest.param(
        SITE,
        ('transport={"a-b"={solver="modflow6_gwt"}, a_b={solver="modflow6_gwt"}}',),
        "E101",
        "[transport.a-b] and [transport.a_b] would write the same field",
        id="one_field_for_two",
    ),
    pytest.param("base = 5\n" + SITE, (), "E101", "base is a text or a list", id="base_number"),
    pytest.param("unset = 5\n" + SITE, (), "E101", "unset is a text or a list", id="unset_number"),
    pytest.param(SITE, ("run.x",), "E101", "--set 'run.x' has no '='", id="set_without_equal"),
    pytest.param(
        SITE, ("site.bogus=1",), "E101", "site.bogus: no such key", id="set_of_an_unknown_key"
    ),
]


@pytest.mark.parametrize(("text", "sets", "code", "start"), ROWS)
def test_a_refused_project(scratch, text, sets, code, start):
    path = scratch / "project.toml"
    path.write_text(text)
    with pytest.raises(ConfigError) as raised:
        load(path, set=read_assignments(sets))
    assert raised.value.code == code
    assert str(raised.value).startswith(f"HMPY.{code}: " + start.format(path=path))
    assert raised.value.exit_code == 14


def test_a_file_in_another_encoding(scratch):
    path = scratch / "project.toml"
    path.write_bytes('[study]\ntitle = "aquifère"\n'.encode("latin-1"))
    with pytest.raises(ConfigError, match="is not valid TOML"):
        load(path)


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
