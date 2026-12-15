"""The register of changes is read once, checked row by row, and holds the delay of an old form."""

from __future__ import annotations

import pytest

from hydromodpy.schema.changes import (
    REGISTER,
    apply_rows,
    config_outlived,
    config_removal_of,
    outlived,
    read,
)

HEAD = 'schema = "hydromodpy.changes.v1"\n'

BUG = '[[bug]]\nid = "b"\nsince = "3.0.0"\nversions = "<3.0.0"\nquantities = ["metrics"]\ntext = "t"\n'
RECIPE = '[[recipe]]\nid = "r"\nsince = "3.0.0"\neffect = "refusal"\nquantities = []\ntext = "t"\n'
DEFAULT = (
    '[[default]]\nid = "d"\nsince = "3.0.0"\nedition = "3.0"\nkey = "solver.x"\nold = 0.5\n'
    'new = 0.45\nquantities = ["metrics"]\ntext = "t"\n'
)
MOVE = '[[migration]]\ndocument = "config"\nold = "a.b"\nnew = "a.c"\nsince = "3.0.0"\n'


def test_shipped_register() -> None:
    assert {bug.id for bug in REGISTER.bugs} >= {
        "discharge_scores_before_period_alignment",
        "voronoi_nwt_boussinesq_fixes_2026_10_09",
        "mf6_computation_top",
    }
    assert REGISTER.recipes and REGISTER.migrations
    ids = [row.id for row in (*REGISTER.bugs, *REGISTER.defaults, *REGISTER.recipes)]
    assert len(ids) == len(set(ids))


# fault name: (register text, the part of the message that names the fix)
FAULTS = {
    "no schema": (BUG, "schema must be"),
    "an unknown top-level key": (HEAD + "other = 1\n", "unknown top-level key 'other'"),
    "a table that is no array": (HEAD + "[bug]\nid = 'x'\n", "must be an array of tables"),
    "a missing field": (HEAD + BUG.replace('text = "t"\n', ""), "missing field 'text'"),
    "an unknown field": (HEAD + BUG + "colour = 1\n", "unknown field 'colour'"),
    "a bad id": (HEAD + BUG.replace('id = "b"', 'id = "B-1"'), "id must match"),
    "an id used by two tables": (
        HEAD + BUG + RECIPE.replace('id = "r"', 'id = "b"'),
        "already used",
    ),
    "a short since": (HEAD + BUG.replace('since = "3.0.0"', 'since = "3.0"'), "since must be"),
    "versions that are no specifier": (
        HEAD + BUG.replace('versions = "<3.0.0"', 'versions = "soon"'),
        "PEP 440",
    ),
    "empty versions": (HEAD + BUG.replace('versions = "<3.0.0"', 'versions = ""'), "PEP 440"),
    "a bug without a quantity": (
        HEAD + BUG.replace('["metrics"]', "[]"),
        "quantities is empty",
    ),
    "a repeated quantity": (
        HEAD + BUG.replace('["metrics"]', '["metrics", "metrics"]'),
        "repeats a token",
    ),
    "a commit that is no sha": (HEAD + BUG + 'commit = "HEAD"\n', "hex sha"),
    "an unknown effect": (HEAD + RECIPE.replace('"refusal"', '"mood"'), "effect must be one of"),
    "a numbers recipe without a quantity": (
        HEAD + RECIPE.replace('"refusal"', '"numbers"'),
        "quantities is empty",
    ),
    "a default whose since is not its edition": (
        HEAD + DEFAULT.replace('since = "3.0.0"', 'since = "3.0.1"'),
        "has since '3.0.0'",
    ),
    "a default with a bad edition": (
        HEAD + DEFAULT.replace('edition = "3.0"', 'edition = "2"'),
        "edition must be a minor version",
    ),
    "a default that moves nothing": (
        HEAD + DEFAULT.replace("new = 0.45", "new = 0.5"),
        "old and new are the same value",
    ),
    "a default that is a table": (
        HEAD + DEFAULT.replace("old = 0.5", "old = { a = 1 }"),
        "not tables",
    ),
    "a migration with two shapes": (
        HEAD + MOVE + 'instead = "x"\n',
        "exactly one shape",
    ),
    "a migration with no shape": (
        HEAD + '[[migration]]\ndocument = "config"\nsince = "3.0.0"\n',
        "exactly one shape",
    ),
    "sealed on a move": (HEAD + MOVE + 'sealed = "drop"\n', "sealed only takes 'drop'"),
    "sealed that is not drop": (
        HEAD
        + '[[migration]]\ndocument = "config"\nold = "a.b"\ninstead = "x"\nsealed = "keep"\n'
        + 'since = "3.0.0"\n',
        "sealed only takes 'drop'",
    ),
    "a rule that is a module path": (
        HEAD + MOVE + 'rule = "hydromodpy.config.config_migration.f"\n',
        "rule must be a name",
    ),
    "a rule with a leading underscore": (HEAD + MOVE + 'rule = "_f"\n', "rule must be a name"),
    "a bad document": (HEAD + MOVE.replace('"config"', '"Config"'), "document must match"),
    "a path that is no dotted path": (HEAD + MOVE.replace('"a.c"', '"a..c"'), "dotted path"),
    "a move to itself": (HEAD + MOVE.replace('"a.c"', '"a.b"'), "same path"),
    "an empty instead": (
        HEAD + '[[migration]]\ndocument = "config"\nold = "a.b"\ninstead = " "\nsince = "3.0.0"\n',
        "instead must be",
    ),
    # A retired key refuses a live file at once, so a 3.0.0 file would stop loading in 3.1.
    "a key retired after a first release": (
        HEAD + '[[migration]]\ndocument = "config"\nold = "a.b"\ninstead = "x"\nsince = "3.1.0"\n',
        "not retired after the first release",
    ),
    "a value renamed to itself": (
        HEAD
        + '[[migration]]\ndocument = "config"\nkey = "a.b"\nold_value = "x"\nnew_value = "x"\n'
        + 'since = "3.0.0"\n',
        "same value",
    ),
    "a value that is a table": (
        HEAD
        + '[[migration]]\ndocument = "config"\nkey = "a.b"\nold_value = { x = 1 }\n'
        + 'new_value = "x"\nsince = "3.0.0"\n',
        "string, a number or a boolean",
    ),
    "the same row twice": (HEAD + MOVE + MOVE.replace('"a.c"', '"a.d"'), "same row as"),
    "a text that does not parse": ("schema = ", "cannot be read"),
}


@pytest.mark.parametrize(("text", "fault"), FAULTS.values(), ids=FAULTS.keys())
def test_register_refusals(text: str, fault: str) -> None:
    with pytest.raises(ValueError, match=fault):
        read(text)


def test_all_faults_at_once() -> None:
    text = HEAD + BUG.replace('id = "b"', 'id = "B"') + MOVE + 'rule = "_f"\n'

    with pytest.raises(ValueError, match=r"2 fault\(s\)"):
        read(text)


def test_unparsable_version() -> None:
    with pytest.raises(ValueError, match="is not a version"):
        outlived("2.0.0", "two")


# A key moved after the first release of a major loads until the next major, so a file
# written for 2.0.0 loads in every 2.x. A move in 2.0.0 is a pre-release form and keeps two minors.
CONFIG_DELAYS = [
    pytest.param("2.0.0", "2.2.0", id="pre-release form"),
    pytest.param("2.0.1", "3.0.0", id="patch after the first release"),
    pytest.param("2.3.0", "3.0.0", id="minor of the line"),
    pytest.param("3.0.0", "3.2.0", id="first release of the next line"),
]


@pytest.mark.parametrize(("since", "refused_from"), CONFIG_DELAYS)
def test_a_configuration_key_loads_through_its_major(since: str, refused_from: str) -> None:
    assert config_removal_of(since) == refused_from
    assert not config_outlived(since, "2.1.9" if since.startswith("2.0") else "2.9.0")
    assert config_outlived(since, refused_from)


# A register of one document, "doc", that a reader converts in memory.
MOVES = read(
    HEAD
    + '[[migration]]\ndocument = "doc"\nold = "a.b"\nnew = "a.c"\nsince = "3.0.0"\n'
    + '[[migration]]\ndocument = "doc"\nold = "items[*].x"\nnew = "items[*].y"\nsince = "3.0.0"\n'
    + '[[migration]]\ndocument = "doc"\nkey = "kind"\nold_value = "old"\nnew_value = "new"\n'
    + 'since = "3.0.0"\nrule = "stamp"\n'
)


def _stamp(document: dict) -> None:
    document["stamped"] = True


def test_rows_move_rename_and_follow_their_rule() -> None:
    payload = {"a": {"b": 1}, "items": [{"x": 1}, {"x": 2}], "kind": "old"}

    moved = apply_rows("doc", payload, register=MOVES, rules={"stamp": _stamp})

    assert moved == {
        "a": {"c": 1},
        "items": [{"y": 1}, {"y": 2}],
        "kind": "new",
        "stamped": True,
    }
    assert payload["a"] == {"b": 1}


def test_a_row_whose_old_path_is_absent_changes_nothing() -> None:
    payload = {"a": {"c": 1}, "items": [], "kind": "new"}

    assert apply_rows("doc", payload, register=MOVES, rules={"stamp": _stamp}) == {
        **payload,
        "stamped": True,
    }


def test_a_row_without_its_rule_is_refused() -> None:
    with pytest.raises(ValueError, match="no rule named 'stamp'"):
        apply_rows("doc", {"kind": "old"}, register=MOVES)
