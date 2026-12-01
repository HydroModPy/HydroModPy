"""The ``[sites]`` section: a campaign over many sites, one recipe per run.

``parallel`` and ``threads_per_case`` are counts, recipe names are file-safe
words, and bind keys and summary columns are dotted paths without an index.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from hydromodpy.config.sites import RecipeSpec, SitesConfig, SitesRunConfig
from hydromodpy.project.launch.plan import is_empty_cell

REFUSALS = [
    pytest.param(
        SitesConfig, {"recipes": {"k2e-5": "k.toml"}}, "'k2e_5'", id="dash in a recipe name"
    ),
    pytest.param(
        SitesConfig, {"recipes": {"base_v2": "project.toml"}}, "_v<N>", id="recipe like a version"
    ),
    pytest.param(SitesConfig, {"recipes": {"a b": "project.toml"}}, "recipe", id="space in a name"),
    pytest.param(SitesConfig, {"recipes": {"é": "project.toml"}}, "recipe", id="accent in a name"),
    pytest.param(SitesConfig, {"recipes": {"a.b": "project.toml"}}, "recipe", id="dot in a name"),
    # TOML reads site.name = "site" as a table site holding a key name.
    pytest.param(
        SitesConfig, {"bind": {"site": {"name": "site"}}}, "without quotes", id="bind not quoted"
    ),
    pytest.param(
        SitesConfig,
        {"bind": {"data.hydrometry.sources[0].path": "path"}},
        "no index",
        id="bind with an index",
    ),
    pytest.param(
        SitesConfig, {"bind": {"site.name": []}}, "name a column", id="bind without a column"
    ),
    pytest.param(
        RecipeSpec,
        {"file": "p.toml", "set": {"flow": {"param": 1}}},
        "without quotes",
        id="inline set not quoted",
    ),
    pytest.param(
        SitesConfig, {"summary": {"columns": ["metrics[0]"]}}, "no index", id="column with index"
    ),
    pytest.param(
        SitesConfig, {"export": [{"format": "csv"}]}, "table or runs", id="export names nothing"
    ),
    pytest.param(
        SitesConfig,
        {"export": [{"table": "by_site", "runs": "best"}]},
        "table or runs",
        id="export names both",
    ),
    pytest.param(
        SitesConfig,
        {"include": ["J0014010"], "exclude": ["J0014010"]},
        "J0014010",
        id="include and exclude overlap",
    ),
    pytest.param(SitesRunConfig, {"parallel": 0}, "parallel", id="zero budget"),
    pytest.param(
        SitesConfig,
        {"export": [{"runs": "best", "variables": ["discharge"]}]},
        "variables is now variable",
        id="the plural key of a pre-release",
    ),
    pytest.param(
        SitesConfig,
        {"summary": {"variables": ["K"]}},
        "variables is now variable",
        id="the plural key of the summary",
    ),
]

VALID = [
    pytest.param({"summary": {"columns": ["checks.budget_pct", "metrics.nse"]}}, id="columns"),
    pytest.param({"export": [{"table": "by_site"}]}, id="export a table"),
    pytest.param(
        {"export": [{"runs": "best", "variable": ["discharge"]}]}, id="export the best runs"
    ),
]


EMPTY_CELLS = [
    pytest.param(None, True, id="none"),
    pytest.param(float("nan"), True, id="nan"),
    pytest.param("  ", True, id="blank text"),
    pytest.param("J0014010", False, id="text"),
    pytest.param(0.0, False, id="zero"),
]


def test_defaults_are_the_measured_budget() -> None:
    run = SitesConfig().run

    assert (run.parallel, run.on_error, run.threads_per_case) == (8, "warn", 1)
    assert (run.keep_attempts, run.prepare_parallel) == (1, 2)
    assert SitesConfig().summary.metrics == ["nse"]


@pytest.mark.parametrize("payload", VALID)
def test_valid_sections_load(payload: dict[str, Any]) -> None:
    SitesConfig.model_validate(payload)


@pytest.mark.parametrize(("model", "payload", "message"), REFUSALS)
def test_refusals(model: type, payload: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        model.model_validate(payload)


@pytest.mark.parametrize(("value", "empty"), EMPTY_CELLS)
def test_empty_cells(value: object, empty: bool) -> None:
    assert is_empty_cell(value) is empty


def test_a_consecutive_metric_is_refused_on_a_window_with_months() -> None:
    from hydromodpy.config.sites import SitesSummaryConfig

    window = {"name": "summer", "start": "2010-01-01", "end": "2012-12-31", "months": [6, 7]}
    with pytest.raises(ValidationError, match=r"'bfi_gap'.*'summer'"):
        SitesSummaryConfig.model_validate({"metrics": ["nse", "bfi_gap"], "window": [window]})
    SitesSummaryConfig.model_validate({"metrics": ["nse"], "window": [window]})
    SitesSummaryConfig.model_validate(
        {"metrics": ["bfi_gap"], "window": [{**window, "months": None}]}
    )


def _param(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "path": "flow.param.K.field.value",
        "bounds": [1e-6, 1e-3],
        "sampling": "log_uniform",
    }
    base.update(over)
    return {key: value for key, value in base.items() if value is not None}


def _design(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"method": "sobol", "n": 8, "seed": 1, "parameters": {"K": _param()}}
    base.update(over)
    return {"design": base}


DESIGN_REFUSALS = [
    pytest.param({"parameters": {"K": _param(path=None)}}, "write path", id="no path"),
    pytest.param({"parameters": {"K": _param(sampling=None)}}, "write sampling", id="no sampling"),
    pytest.param(
        {"parameters": {"K": _param(sampling="normal")}}, "no stratified design", id="normal"
    ),
    pytest.param(
        {"parameters": {"K": _param(mode="scale", bounds=[0.5, 2.0], sampling="uniform")}},
        "mode = 'scale' is not read",
        id="scale mode",
    ),
    pytest.param(
        {"parameters": {"K": _param(search_space="log")}}, "search_space is not read", id="space"
    ),
    pytest.param({"parameters": {"K": _param(units="m/s")}}, "units is not read", id="units"),
    pytest.param({"parameters": {"K": _param(bounds=None)}}, "write bounds", id="no bounds"),
    pytest.param(
        {"parameters": {"K": _param(bounds=[2.0, 1.0], sampling="uniform")}},
        "not ordered",
        id="bounds reversed",
    ),
    pytest.param(
        {"parameters": {"K": _param(bounds=[0.0, 1.0])}},
        "strictly positive",
        id="log from zero",
    ),
    pytest.param({"method": "halton"}, "is not a design, known", id="unknown method"),
    pytest.param({"options": {"n_samples": 8}}, "written n", id="n_samples option"),
    pytest.param(
        {"options": {"points_per_dim": 3}}, "belongs to grid, not to sobol", id="option of grid"
    ),
    pytest.param({"options": {"nonsense": 1}}, "options:", id="unknown option"),
    pytest.param({"n": None}, "n is required and positive", id="sobol without n"),
    pytest.param({"n": 0}, "n is required and positive", id="zero n"),
    pytest.param({"n": [8, 8]}, "list of lots for lhs only", id="lots for sobol"),
    pytest.param(
        {"method": "grid", "n": 8, "seed": None}, "grid takes no n", id="n written for a grid"
    ),
    pytest.param({"seed": None}, "seed is required for sobol", id="sobol without seed"),
    pytest.param({"parameters": {}}, "declares no parameter", id="no parameter"),
    pytest.param(
        {"parameters": {"K": _param(), "K2": _param()}}, "both draw", id="same path twice"
    ),
]


@pytest.mark.parametrize(("over", "message"), DESIGN_REFUSALS)
def test_design_refusals(over: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        SitesConfig.model_validate(_design(**over))


def test_a_valid_design_loads() -> None:
    design = SitesConfig.model_validate(_design()).design
    assert design is not None
    assert list(design.parameters) == ["K"]
    SitesConfig.model_validate(_design(method="lhs", n=[4, 4]))
    SitesConfig.model_validate(_design(method="grid", n=None, seed=None, options={}))
