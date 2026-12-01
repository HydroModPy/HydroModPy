"""A [sites.design] plan: points drawn at each expansion become the recipes of the base recipe."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from hydromodpy.core.toml_io.paths import lookup
from hydromodpy.project.launch.plan import (
    SitesProjectError,
    expand_plan,
    group_issues,
    write_plan_draft,
)
from hydromodpy.results.plan_store import read_plan
from tests.unit.project.launch.test_plan import _K_PATH, _seal, write_sites_project

_PARAMETER = f"""
[sites.design.parameters.K]
path = "{_K_PATH}"
bounds = [1e-7, 1e-3]
sampling = "log_uniform"
"""


def _design(
    method: str = "sobol", n: str = "n = 4", seed: str = "seed = 3", extra: str = ""
) -> str:
    return (
        f'\n[sites.design]\nmethod = "{method}"\n{n}\n{seed}\nrecipe = "base"\n{extra}{_PARAMETER}'
    )


def _project(tmp_path: Path, design: str | None = None, **kwargs) -> Path:
    return write_sites_project(
        tmp_path, k_column=False, sites_extra=design if design is not None else _design(), **kwargs
    )


def _rewrite(project: Path, old: str, new: str) -> None:
    file = project / "project.toml"
    file.write_text(file.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")


def _expand(project: Path):
    return expand_plan(project, project / "project.toml")


def _ids(draft) -> list[str]:
    return [case.case_id for case in draft.cases]


def _hashes(draft) -> dict[str, str | None]:
    return {case.case_id: case.config_hash for case in draft.cases}


def test_points_are_cases_named_by_site_and_point(tmp_path: Path) -> None:
    draft = _expand(_project(tmp_path))

    assert draft.ok, group_issues(draft.errors)
    sobol = [f"{site}-p{i:04d}" for site in ("nancon", "couesnon") for i in range(1, 5)]
    assert sorted(case.case_id for case in draft.cases if "-p" in case.case_id) == sorted(sobol)
    # The recipe that is not the base still runs once per site.
    assert {"nancon-k2e_5", "couesnon-k2e_5"} <= set(_ids(draft))
    drawn = [float(lookup(c.document, _K_PATH)) for c in draft.cases if c.recipe.startswith("p")]
    assert all(1e-7 <= k <= 1e-3 for k in drawn)
    assert len(set(drawn)) == 4


def test_two_expansions_give_the_same_cases_and_hashes(tmp_path: Path) -> None:
    project = _project(tmp_path)
    assert _hashes(_expand(project)) == _hashes(_expand(project))
    assert _ids(_expand(project)) == _ids(_expand(project))


def test_doubling_a_sobol_n_keeps_the_first_cases(tmp_path: Path) -> None:
    project = _project(tmp_path)
    four = _hashes(_expand(project))
    _rewrite(project, "n = 4", "n = 8")
    eight = _hashes(_expand(project))

    assert len(eight) == len(four) + 8
    assert {case: key for case, key in eight.items() if case in four} == four


def test_lhs_lots_keep_the_earlier_lots(tmp_path: Path) -> None:
    project = _project(tmp_path, _design("lhs", "n = [3]"))
    first = _expand(project)
    assert sorted(c.recipe for c in first.cases if c.site == "nancon" and c.recipe[0] == "b") == [
        "b1p0001",
        "b1p0002",
        "b1p0003",
    ]
    _rewrite(project, "n = [3]", "n = [3, 2]")
    second = _expand(project)

    kept = _hashes(first)
    assert {case: key for case, key in _hashes(second).items() if case in kept} == kept
    assert "nancon-b2p0002" in _ids(second)


def test_sobol_not_a_power_of_two_warns_and_does_not_refuse(tmp_path: Path) -> None:
    draft = _expand(_project(tmp_path, _design(n="n = 6")))

    assert draft.ok
    assert any("power of two" in line for line in group_issues(draft.warnings))


def test_the_drawn_values_reach_cases_csv_without_a_new_schema(tmp_path: Path) -> None:
    project = _project(tmp_path)
    draft = _expand(project)
    plan_dir = write_plan_draft(project, draft)

    header = (plan_dir / "cases.csv").read_text(encoding="utf-8").splitlines()[0]
    assert header.endswith(",K")
    frame = pd.read_csv(plan_dir / "cases.csv", dtype=str, keep_default_na=False)
    by_id = frame.set_index("case_id")["K"]
    point = next(c for c in draft.cases if c.case_id == "nancon-p0002")
    assert float(by_id["nancon-p0002"]) == float(lookup(point.document, _K_PATH))
    assert by_id["nancon-k2e_5"] == ""
    stored = read_plan(project)
    assert stored.plan.schema_ == "hydromodpy.plan.v2"
    assert stored.plan.design_columns == ["K"]
    assert "K" not in stored.sites.columns
    assert stored.design is not None and len(stored.design) == len(draft.cases)


def test_a_plan_without_a_design_writes_the_same_plan_json(tmp_path: Path) -> None:
    project = write_sites_project(tmp_path)
    plan_dir = write_plan_draft(project, _expand(project))

    assert "design_columns" not in (plan_dir / "plan.json").read_text(encoding="utf-8")


def test_an_unsealed_plan_can_change_its_size(tmp_path: Path) -> None:
    project = _project(tmp_path, _design("lhs", "n = [4]"))
    write_plan_draft(project, _expand(project))
    _rewrite(project, "n = [4]", "n = [6]")

    assert _expand(project).ok


# -- refusals -------------------------------------------------------------------


def _parameter(name: str = "K", path: str = _K_PATH) -> str:
    return (
        f'[sites.design.parameters.{name}]\npath = "{path}"\n'
        'bounds = [1e-7, 1e-3]\nsampling = "log_uniform"\n'
    )


def _with_design(recipe: str | None, parameters: str) -> str:
    recipe_line = f'recipe = "{recipe}"\n' if recipe else ""
    return f'\n[sites.design]\nmethod = "sobol"\nn = 4\nseed = 3\n{recipe_line}{parameters}'


_REFUSED_PARAMETERS = [
    ("case_column", _parameter("site"), "is a column the plan writes for each case"),
    ("recipe_column", _parameter("recipe"), "is a column the plan writes for each case"),
    ("site_table_column", _parameter("gauge"), "is also a column of"),
    ("unknown_key", _parameter("K", "flow.param.K.nothing"), "'hmp config targets' lists the keys"),
    ("key_path_with_index", _parameter("K", "flow.param[0].K"), "a key path takes no index"),
    ("table_not_number", _parameter("T", "flow.bc.drainage"), "a drawn value is one number"),
    (
        "site_scoped_key",
        _parameter("X", "geographic.catchment.x_outlet"),
        "belongs to one catchment",
    ),
]


@pytest.mark.parametrize(
    ("parameters", "message"),
    [pytest.param(p, m, id=i) for i, p, m in _REFUSED_PARAMETERS],
)
def test_a_refused_parameter_names_the_reason(
    tmp_path: Path, parameters: str, message: str
) -> None:
    project = _project(tmp_path, _with_design("base", parameters))

    with pytest.raises(SitesProjectError, match=message):
        _expand(project)


def test_a_parameter_on_a_key_bound_in_the_project_is_refused(tmp_path: Path) -> None:
    project = write_sites_project(
        tmp_path, k_column=True, sites_extra=_with_design("base", _parameter())
    )

    with pytest.raises(SitesProjectError, match="is also bound in .sites.bind.. A key has one"):
        _expand(project)


def _add_file(project: Path, name: str, text: str) -> None:
    (project / name).write_text(f'base_config = "project.toml"\n{text}', encoding="utf-8")
    _rewrite(project, "[sites.recipes]\n", f'[sites.recipes]\n{name[:-5]} = "{name}"\n')


def test_a_recipe_file_that_binds_a_drawn_key_is_refused(tmp_path: Path) -> None:
    project = _project(tmp_path, _with_design("mine", _parameter()))
    _add_file(project, "mine.toml", f'[sites.bind]\n"{_K_PATH}" = "k"\n')

    with pytest.raises(SitesProjectError, match="binds flow.param.K.field.value in .sites.bind"):
        _expand(project)


def test_a_recipe_file_with_calibration_is_refused(tmp_path: Path) -> None:
    project = _project(tmp_path, _with_design("mine", _parameter()))
    _add_file(project, "mine.toml", "[calibration.parameters.K]\nbounds = [1e-6, 1e-4]\n")

    with pytest.raises(SitesProjectError, match="holds .calibration.. A plan of experiments"):
        _expand(project)


def test_a_project_without_recipes_varies_its_own_file(tmp_path: Path) -> None:
    project = _project(tmp_path, _with_design(None, _parameter()))
    text = (project / "project.toml").read_text(encoding="utf-8")
    start, end = text.index("[sites.recipes]"), text.index("[sites.bind]")
    (project / "project.toml").write_text(text[:start] + text[end:], encoding="utf-8")

    draft = _expand(project)

    assert draft.ok, group_issues(draft.errors)
    assert sorted({case.recipe for case in draft.cases}) == ["p0001", "p0002", "p0003", "p0004"]


def test_a_design_without_recipe_in_a_project_of_several_is_refused(tmp_path: Path) -> None:
    project = _project(tmp_path, _with_design(None, _parameter()))

    with pytest.raises(SitesProjectError, match="declares 2 recipes .base, k2e_5.. Name the one"):
        _expand(project)


def test_a_design_on_an_undeclared_recipe_is_refused(tmp_path: Path) -> None:
    project = _project(tmp_path, _with_design("nope", _parameter()))

    with pytest.raises(SitesProjectError, match="recipe 'nope' is not declared, found base, k2e_5"):
        _expand(project)


def test_a_design_on_a_recipe_that_sets_a_drawn_key_is_refused(tmp_path: Path) -> None:
    project = _project(tmp_path, _with_design("k2e_5", _parameter()))

    with pytest.raises(SitesProjectError, match="recipe 'k2e_5' sets flow.param.K.field.value"):
        _expand(project)


def test_a_point_named_like_a_declared_recipe_is_refused(tmp_path: Path) -> None:
    project = _project(tmp_path, _with_design("base", _parameter()))
    _rewrite(project, "[sites.recipes]\n", '[sites.recipes]\np0002 = "project.toml"\n')

    with pytest.raises(SitesProjectError, match="point name.s. p0002 are also declared recipes"):
        _expand(project)


def test_a_design_on_a_recipe_of_the_recipes_table_is_refused(tmp_path: Path) -> None:
    project = _project(tmp_path, _with_design("low", _parameter()))
    _rewrite(
        project, 'table = "sites.csv"\n', 'table = "sites.csv"\nrecipes_table = "recipes.csv"\n'
    )
    (project / "recipes.csv").write_text("recipe\nlow\n", encoding="utf-8")

    with pytest.raises(SitesProjectError, match="recipe 'low' comes from the recipes_table"):
        _expand(project)


def test_set_and_env_on_a_drawn_key_are_refused(tmp_path: Path) -> None:
    project = _project(tmp_path)
    nested = {"flow": {"param": {"K": {"field": {"value": 1e-5}}}}}

    with pytest.raises(SitesProjectError, match="overwrite every point at once"):
        expand_plan(project, project / "project.toml", set_overrides=nested)
    env = {"HMP_SET_flow__param__K__field__value": "1e-5"}
    with pytest.raises(SitesProjectError, match="HMP_SET_.* writes flow.param.K.field.value"):
        expand_plan(project, project / "project.toml", env=env)


def test_a_site_override_on_a_drawn_key_is_refused(tmp_path: Path) -> None:
    project = _project(tmp_path)
    (project / "site_overrides" / "nancon.toml").write_text(
        "[flow.param.K.field]\nvalue = 1e-5\n", encoding="utf-8"
    )

    with pytest.raises(SitesProjectError, match="nancon.toml writes flow.param.K.field.value"):
        _expand(project)


def _seal_points(project: Path, draft, count: int) -> None:
    points = [case for case in draft.cases if case.recipe.startswith("p")][:count]
    for case in points:
        _seal(project, case.case_id, case.config_hash)


def _move_stored_points(plan_dir: Path, count: int) -> None:
    file = plan_dir / "cases.csv"
    frame = pd.read_csv(file, dtype=str, keep_default_na=False)
    rows = frame.index[frame["recipe"].str.startswith("p")][:count]
    frame.loc[rows, "K"] = "1e-9"
    frame.to_csv(file, index=False)


@pytest.mark.parametrize(("sealed", "tail"), [(1, ""), (5, " and 2 more")])
def test_sealed_cases_whose_points_moved_are_refused(
    tmp_path: Path, sealed: int, tail: str
) -> None:
    project = _project(tmp_path)
    draft = _expand(project)
    plan_dir = write_plan_draft(project, draft)
    _seal_points(project, draft, sealed)
    _move_stored_points(plan_dir, sealed)

    with pytest.raises(SitesProjectError, match=f"points of {sealed} sealed case") as caught:
        _expand(project)
    assert tail in str(caught.value)


def test_moved_points_of_cases_that_never_ran_are_not_refused(tmp_path: Path) -> None:
    project = _project(tmp_path)
    plan_dir = write_plan_draft(project, _expand(project))
    _move_stored_points(plan_dir, 3)

    assert _expand(project).ok


def test_a_stored_plan_without_design_does_not_block_a_new_design(tmp_path: Path) -> None:
    project = write_sites_project(tmp_path, k_column=False)
    write_plan_draft(project, _expand(project))
    _rewrite(project, "[sites.recipes]", _with_design("base", _parameter()) + "\n[sites.recipes]")

    assert _expand(project).ok


def test_a_new_seed_is_a_new_plan_and_does_not_compare_points(tmp_path: Path) -> None:
    project = _project(tmp_path)
    draft = _expand(project)
    write_plan_draft(project, draft)
    _seal_points(project, draft, 2)
    _rewrite(project, "seed = 3", "seed = 4")

    assert _expand(project).ok
