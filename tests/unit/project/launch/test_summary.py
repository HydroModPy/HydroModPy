"""``hmp campaign collect`` writes ``summary/`` of a project from its runs.

Every run here is a sealed directory written by ``RunRecord.write``, every
failure an ``outcome.json``, and the plan a real ``plan/<hash>/``. The collect
refreshes the index itself, then writes the tables by case and by site, the
map, the cohort figures, the exports of ``[[sites.export]]``, a page, a dated
README and an RO-Crate.

``[sites.summary] rank_by`` names the metric of the best case, whatever the order of
``metrics``, and an evaluated run is a calibrated run for the summary.
"""

from __future__ import annotations

import csv
import json
from datetime import UTC, date, datetime
from pathlib import Path

import pandas as pd
import pytest
from pydantic import ValidationError

import hydromodpy as hmp
from hydromodpy.config.sites import SitesConfig
from hydromodpy.core.site.row import SITE_ROW_COLUMNS, SiteRow
from hydromodpy.project.launch import summary as summary_module
from hydromodpy.project.launch.summary import collect_project
from hydromodpy.project.launch.summary_tables import CASE_COLUMNS, SummaryError
from hydromodpy.results.identity import read_identity_from
from hydromodpy.results.ledger import Ledger
from hydromodpy.results.metric_rule import DateWindow
from hydromodpy.results.plan_store import Plan, PlanCase, write_plan
from hydromodpy.results.record.checks import CalibratedBy
from hydromodpy.results.record.manifest import MetricRow
from hydromodpy.results.record.record import RunRecord
from hydromodpy.results.run.sealed import MixedWindowsError
from hydromodpy.results.run.sealed_facts import UnreadableManifestError
from hydromodpy.results.storage.contract import TABLES_DIRNAME
from hydromodpy.results.storage.run_profile import Profile, ProfileLine, write_profile
from hydromodpy.results.validity_rules import CALIBRATED_LABELS
from tests._helpers.sealed_runs import WINDOW, seal_run, write_attempt, write_session_dir
from tests._helpers.session_documents import calibration_window
from tests.unit.api.test_facade import _campaign

OTHER_WINDOW = DateWindow(start=date(2010, 1, 1), end=date(2014, 12, 31))


PROJECT_TOML = """\
[sites]
table = "sites.csv"

[sites.summary]
metrics = ["nse", "kge"]
parameters = ["K"]
columns = ["checks.budget_pct", "metrics.nse"]
{summary_extra}

{exports}

[publication]
license = "CC-BY-4.0"
creators = ["A. Hydrogeologist"]
"""


def _project(tmp_path: Path, *, summary_extra: str = "", exports: str = "") -> Path:
    root = tmp_path / "bretagne_k"
    root.mkdir()
    (root / "project.toml").write_text(
        PROJECT_TOML.format(summary_extra=summary_extra, exports=exports), encoding="utf-8"
    )
    return root


def _plan(root: Path, case_ids: list[str]) -> None:
    cases = [
        PlanCase(
            case_id=case_id,
            site=case_id.split("-")[0],
            recipe=case_id.split("-")[1],
            config_hash="c0ffee",
            config_path=f"{case_id}.toml",
        )
        for case_id in case_ids
    ]
    plan = Plan(
        plan_hash="a3f9c2e1",
        hydromodpy_version="2.0.0a5",
        created_at=datetime(2026, 10, 15, tzinfo=UTC),
        n_cases=len(cases),
    )
    sites = pd.DataFrame({"site": sorted({case.site for case in cases})}, dtype=str)
    write_plan(root, plan, sites, cases, {case.case_id: "[flow]\n" for case in cases})


def _seal(
    root: Path,
    site: str,
    recipe: str,
    *,
    nse: float,
    kge: float | None = None,
    k: float = 1e-5,
    calibrated: bool = False,
    window: DateWindow = WINDOW,
    version: int = 1,
    objective: float | None = None,
    overrides: dict | None = None,
    x_outlet: float = 350000.0,
) -> Path:
    """Seal ``runs/<site>-<recipe>[_vN]`` and return its directory."""
    case_id = f"{site}-{recipe}"
    name = case_id if version == 1 else f"{case_id}_v{version}"
    cost_fields = (
        {}
        if objective is None
        else {
            "metric": "nse_log",
            "cost": objective,
            "windows": calibration_window(window.start, window.end),
        }
    )
    seal_run(
        root,
        name,
        project=root.name,
        site=site,
        recipe=recipe,
        nse=nse,
        window=window,
        parameters={"K": k},
        calibrated_by=(
            CalibratedBy(
                session_id=f"s_{case_id}",
                phase="steady_k",
                trial=4,
                session_status="completed",
                **cost_fields,
            )
            if calibrated
            else None
        ),
    )
    run_dir = root / "runs" / name
    record = RunRecord.read(run_dir)
    metrics = list(record.metrics)
    if kge is not None:
        base = metrics[0]
        metrics.append(base.model_copy(update={"metric": "kge", "value": kge}))
        metrics.append(MetricRow(station="elsewhere", variable="discharge", metric="kge", value=-9))
    update: dict = {
        "metrics": metrics,
        "lineage": record.lineage.model_copy(update={"overrides": overrides or {}}),
        "site": record.site.model_copy(update={"x_outlet": x_outlet}),
    }
    record.model_copy(update=update).write(run_dir)
    return run_dir


def _timeseries(run_dir: Path, sim_id: str) -> None:
    times = pd.date_range("2016-01-01", periods=3, freq="D", tz="UTC")
    frame = pd.DataFrame(
        {
            "sim_id": sim_id,
            "station_id": "J0014010",
            "variable": "discharge",
            "source": ["simulated"] * 3 + ["observed"] * 3,
            "timestep": [0, 1, 2] * 2,
            "time": list(times) * 2,
            "value": [1.0, 2.0, 3.0, 1.1, 2.1, 3.1],
            "unit": "m3 s-1",
        }
    )
    frame.to_parquet(run_dir / TABLES_DIRNAME / "timeseries.parquet")


@pytest.fixture
def campaign(tmp_path: Path) -> Path:
    """Two sites, a base and a calibration recipe each, one failure, one case not run."""
    root = _project(tmp_path)
    _plan(
        root,
        ["J0014010-base", "J0014010-calage", "J0170000-base", "J0170000-calage", "J0200000-base"],
    )
    _seal(root, "J0014010", "base", nse=0.81, kge=0.70, k=2e-5)
    _seal(root, "J0014010", "calage", nse=0.62, kge=0.60, k=6.1e-6, calibrated=True, objective=0.7)
    _seal(root, "J0170000", "calage", nse=0.55, kge=0.50, k=3e-6, calibrated=True, objective=0.6)
    write_attempt(
        root, "runs/J0170000-base", status="failed", case_id="J0170000-base", site="J0170000"
    )
    return root


def test_by_case_table(campaign: Path) -> None:
    collect_project(campaign)

    by_case = pd.read_parquet(campaign / "summary" / "by_case.parquet").set_index("case_id")
    assert list(by_case.index) == [
        "J0014010-base",
        "J0014010-calage",
        "J0170000-base",
        "J0170000-calage",
        "J0200000-base",
    ]
    assert list(by_case.columns[: len(CASE_COLUMNS) - 1]) == list(CASE_COLUMNS[1:])
    assert by_case.loc["J0014010-base", "status"] == "completed"
    assert by_case.loc["J0170000-base", "status"] == "failed"
    assert by_case.loc["J0170000-base", "error_type"] == "SolverError"
    assert by_case.loc["J0200000-base", "status"] == "planned"
    assert by_case.loc["J0014010-calage", "label"] == "calibrated"
    assert by_case.loc["J0014010-base", "label"] == "exploratory"
    assert by_case.loc["J0014010-base", "K"] == pytest.approx(2e-5)
    assert by_case.loc["J0014010-base", "kge"] == pytest.approx(0.70)
    assert by_case.loc["J0014010-base", "score_window_start"] == "2016-01-01"
    assert by_case.loc["J0014010-base", "checks.budget_pct"] == pytest.approx(0.8)
    assert by_case.loc["J0014010-base", "metrics.nse"] == pytest.approx(0.81)
    csv_rows = pd.read_csv(campaign / "summary" / "by_case.csv")
    assert len(csv_rows) == 5


def test_by_site_best_case(campaign: Path) -> None:
    collect_project(campaign)

    by_site = pd.read_parquet(campaign / "summary" / "by_site.parquet").set_index("site")
    # The base case scores higher but is not calibrated: best = "calibrated" skips it.
    assert by_site.loc["J0014010", "best_case"] == "J0014010-calage"
    assert by_site.loc["J0014010", "K"] == pytest.approx(6.1e-6)
    assert by_site.loc["J0014010", "n_cases"] == 2
    assert by_site.loc["J0014010", "n_completed"] == 2
    assert by_site.loc["J0170000", "best_case"] == "J0170000-calage"
    assert pd.isna(by_site.loc["J0200000", "best_case"])
    assert by_site.loc["J0014010", "area_km2"] == pytest.approx(65.2)
    assert by_site.loc["J0014010", "crs"] == "EPSG:2154"


def test_session_objective_beside_nse(campaign: Path) -> None:
    collect_project(campaign)

    by_site = pd.read_parquet(campaign / "summary" / "by_site.parquet").set_index("site")
    row = by_site.loc["J0014010"]
    assert row["calibrated_by_metric"] == "nse_log"
    assert row["calibrated_by_cost"] == pytest.approx(0.7)
    assert row["nse"] == pytest.approx(0.62)
    assert row["score_window_start"] == "2016-01-01"
    assert row["calibrated_by_window_start"] == "2016-01-01"


def test_latest_version_is_collected(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _seal(root, "J0014010", "base", nse=0.40)
    _seal(
        root,
        "J0014010",
        "base",
        nse=0.75,
        version=2,
        overrides={"flow.param.K.field.value": 2e-5},
    )

    collect_project(root)

    by_case = pd.read_parquet(root / "summary" / "by_case.parquet")
    assert len(by_case) == 1
    row = by_case.iloc[0]
    assert row["rel_dir"] == "runs/J0014010-base_v2"
    assert row["version"] == 2
    assert row["nse"] == pytest.approx(0.75)
    assert row["overrides"] == "flow.param.K.field.value=2e-05"


def test_mixed_windows_need_flag(tmp_path: Path) -> None:
    root = _project(tmp_path, summary_extra='best = "any"')
    _seal(root, "J0014010", "base", nse=0.81)
    _seal(root, "J0170000", "base", nse=0.55, window=OTHER_WINDOW)

    with pytest.raises(MixedWindowsError, match="--mixed-windows") as refused:
        collect_project(root)
    assert "2010-01-01" in str(refused.value)
    assert "J0170000-base" in str(refused.value)
    assert not (root / "summary" / "by_site.parquet").exists()

    collect_project(root, mixed_windows=True)

    by_site = pd.read_parquet(root / "summary" / "by_site.parquet").set_index("site")
    assert by_site.loc["J0170000", "score_window_start"] == "2010-01-01"
    assert by_site.loc["J0014010", "score_window_start"] == "2016-01-01"


def test_unknown_column_refused(tmp_path: Path) -> None:
    root = _project(tmp_path)
    toml = (root / "project.toml").read_text(encoding="utf-8")
    (root / "project.toml").write_text(
        toml.replace('"metrics.nse"]', '"checks.budget_pc"]'), encoding="utf-8"
    )
    _seal(root, "J0014010", "base", nse=0.81)

    with pytest.raises(SummaryError, match="checks.budget_pc"):
        collect_project(root)


def test_write_sites_table(campaign: Path) -> None:
    paths = collect_project(campaign, write_sites=True)

    assert paths.catalog == campaign / "summary" / "catalog.csv"
    with paths.catalog.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        assert tuple(reader.fieldnames or ()) == SITE_ROW_COLUMNS
        rows = [SiteRow.from_mapping(record) for record in reader]
    assert [row.site for row in rows] == ["J0014010", "J0170000", "J0200000"]
    assert rows[0].gauge == "J0014010"
    assert rows[0].x_outlet == pytest.approx(350000.0)
    assert rows[0].crs == "EPSG:2154"
    assert rows[2].x_outlet is None


def test_sites_exports(tmp_path: Path) -> None:
    exports = """\
[[sites.export]]
table = "by_site"
format = "csv"

[[sites.export]]
table = "by_case"
format = "parquet"

[[sites.export]]
runs = "best"
variable = ["discharge"]
format = "csv"
"""
    root = _project(tmp_path, exports=exports)
    run_dir = _seal(root, "J0014010", "calage", nse=0.62, calibrated=True)
    _timeseries(run_dir, RunRecord.read(run_dir).run.sim_id)

    collect_project(root)

    exports_dir = root / "summary" / "exports"
    assert (exports_dir / "by_site.csv").read_bytes() == (
        root / "summary" / "by_site.csv"
    ).read_bytes()
    assert pd.read_parquet(exports_dir / "by_case.parquet")["case_id"].tolist() == [
        "J0014010-calage"
    ]
    series = pd.read_csv(exports_dir / "best" / "J0014010_discharge.csv")
    assert series["variable"].unique().tolist() == ["discharge"]
    assert series["case_id"].unique().tolist() == ["J0014010-calage"]
    identity = read_identity_from(exports_dir / "best" / "J0014010_discharge.csv")
    assert identity is not None and identity.case_id == "J0014010-calage"
    assert identity.label == "calibrated"
    ledger = Ledger.read(exports_dir)
    assert sorted(entry.file for entry in ledger.entries) == [
        "best/J0014010_discharge.csv",
        "by_case.parquet",
        "by_site.csv",
    ]
    by_file = {entry.file: entry for entry in ledger.entries}
    assert by_file["best/J0014010_discharge.csv"].identity.case_id == "J0014010-calage"
    assert by_file["by_site.csv"].identity is None
    assert by_file["by_site.csv"].options == {"table": "by_site"}


def test_cohort_figures(tmp_path: Path) -> None:
    root = _project(
        tmp_path,
        summary_extra=('best = "any"\nfigures = ["map", "distribution"]\nvariable = ["K", "nse"]'),
    )
    _seal(root, "J0014010", "base", nse=0.81, k=2e-5)
    _seal(root, "J0170000", "base", nse=0.55, k=3e-6, x_outlet=360000.0)

    paths = collect_project(root)

    names = sorted(path.name for path in paths.figures.glob("*.png"))
    assert names == [
        "distribution_K.png",
        "distribution_nse.png",
        "map_K.png",
        "map_nse.png",
    ]
    ledger = Ledger.read(paths.figures)
    entry = ledger.entry_for("map_K.png")
    assert entry is not None
    assert entry.producer == "display.figures.map"
    assert entry.options == {"variable": "K"}
    page = paths.report.read_text(encoding="utf-8")
    assert "../figures/map_K.png" in page


def test_a_second_collect_keeps_the_comparisons(campaign: Path) -> None:
    compare = campaign / "summary" / "report" / "compare" / "a-vs-b"
    compare.mkdir(parents=True)
    (compare / "README.md").write_text("# a vs b\n", encoding="utf-8")

    collect_project(campaign)
    collect_project(campaign)

    assert (compare / "README.md").is_file()
    assert "compare/a-vs-b/README.md" in (campaign / "summary" / "report" / "index.html").read_text(
        encoding="utf-8"
    )


def test_project_without_sites(tmp_path: Path) -> None:
    root = tmp_path / "nancon"
    root.mkdir()
    (root / "project.toml").write_text('[site]\nname = "nancon"\n', encoding="utf-8")
    seal_run(root, "nancon_monthly", project="nancon", site="nancon", nse=0.7)

    paths = collect_project(root)

    by_case = pd.read_parquet(paths.by_case)
    assert by_case["case_id"].tolist() == ["nancon_monthly"]
    assert "kge" not in by_case.columns
    by_site = pd.read_parquet(paths.by_site)
    # Not calibrated: the default best = "calibrated" leaves the site without a best case.
    assert by_site["site"].tolist() == ["nancon"]
    assert pd.isna(by_site.loc[0, "best_case"])


def test_unreadable_manifest_stops(tmp_path: Path) -> None:
    root = _project(tmp_path)
    run_dir = _seal(root, "J0014010", "base", nse=0.81)
    collect_project(root)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest["run"]["solver"] = {"not": "a solver name"}
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(UnreadableManifestError, match="J0014010-base") as refused:
        collect_project(root)
    assert "do not read under HydroModPy" in str(refused.value)


def test_skipped_figure_is_named(tmp_path: Path) -> None:
    root = _project(
        tmp_path,
        summary_extra='best = "any"\nfigures = ["distribution"]\nvariable = ["K", "kge"]',
    )
    _seal(root, "J0014010", "base", nse=0.81, k=2e-5)

    paths = collect_project(root)

    assert sorted(path.name for path in paths.figures.glob("*.png")) == ["distribution_K.png"]
    (skipped,) = paths.skipped
    assert skipped.startswith("distribution of kge: ")
    assert "distribution of kge" in paths.report.read_text(encoding="utf-8")


def test_failed_collect_keeps_figures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(
        tmp_path, summary_extra='best = "any"\nfigures = ["distribution"]\nvariable = ["K"]'
    )
    _seal(root, "J0014010", "base", nse=0.81, k=2e-5)
    first = collect_project(root)
    drawn = (first.figures / "distribution_K.png").read_bytes()

    def broken(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(summary_module, "write_exports", broken)
    with pytest.raises(OSError, match="disk full"):
        collect_project(root)

    assert (first.figures / "distribution_K.png").read_bytes() == drawn
    assert Ledger.read(first.figures).entry_for("distribution_K.png") is not None
    assert [path.name for path in (root / "summary").iterdir() if path.name.startswith(".")] == []


def test_mesh_time_place_from_seal(tmp_path: Path) -> None:
    root = _project(tmp_path, summary_extra='best = "any"')
    run_dir = _seal(root, "J0014010", "base", nse=0.81)
    record = RunRecord.read(run_dir)
    catchment = {
        "catch_area": "64.62",
        "dem_res": "75.0",
        "x_outlet_snapped": "389175.0",
        "y_outlet_snapped": "6816450.0",
    }
    solve = MetricRow(
        station="flow_main::modflow6",
        variable="runtime",
        metric="flow_solve_time_seconds",
        value=26.3,
    )
    record.model_copy(
        update={
            "site": record.site.model_copy(update={"area_km2": None, "dem_resolution_m": None}),
            "geometry": record.geometry.model_copy(
                update={"mesh_engine": "voronoi", "catchment": catchment}
            ),
            "metrics": [*record.metrics, solve],
        }
    ).write(run_dir)

    paths = collect_project(root)

    case = pd.read_parquet(paths.by_case).iloc[0]
    assert case["mesh_engine"] == "voronoi"
    assert case["flow_solve_time_s"] == pytest.approx(26.3)
    site = pd.read_parquet(paths.by_site).iloc[0]
    assert site["area_km2"] == pytest.approx(64.62)
    assert site["dem_resolution_m"] == pytest.approx(75.0)
    assert (site["snapped_x"], site["snapped_y"]) == (389175.0, 6816450.0)


def _run_with_sealed_solve_time(tmp_path: Path) -> tuple[Path, Path]:
    """One run whose seal says the flow solve took 26.3 s."""
    root = _project(tmp_path, summary_extra='best = "any"')
    run_dir = _seal(root, "J0014010", "base", nse=0.81)
    record = RunRecord.read(run_dir)
    sealed = MetricRow(
        station="flow_main::modflow6",
        variable="runtime",
        metric="flow_solve_time_seconds",
        value=26.3,
    )
    record.model_copy(update={"metrics": [*record.metrics, sealed]}).write(run_dir)
    return root, run_dir


STARTED = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)
PROFILE_SOLVES = [
    ProfileLine(kind="solve", name=name, attempt=1, started_at=STARTED, duration_s=seconds)
    for name, seconds in (("flow_main::modflow6", 12.5), ("transport::modpath", 40.0))
]

SOLVE_TIMES = [
    pytest.param(Profile(lines=PROFILE_SOLVES), 12.5, id="profile first"),  # flow line, s
    pytest.param(Profile(), 26.3, id="profile without a solve line"),  # the seal, s
]


@pytest.mark.parametrize(("profile", "solve_time_s"), SOLVE_TIMES)
def test_solve_time(tmp_path: Path, profile: Profile, solve_time_s: float) -> None:
    root, run_dir = _run_with_sealed_solve_time(tmp_path)
    write_profile(run_dir, profile)

    paths = collect_project(root)

    case = pd.read_parquet(paths.by_case).iloc[0]
    assert case["flow_solve_time_s"] == pytest.approx(solve_time_s)


def test_calibration_row_session_time(tmp_path: Path) -> None:
    root = _project(tmp_path, summary_extra='best = "any"')
    _seal(root, "J0014010", "calage", nse=0.62, calibrated=True)
    started = datetime(2026, 10, 1, 8, 0, tzinfo=UTC)
    write_session_dir(
        root, "J0014010-calage", case_id="J0014010-calage", site="J0014010", started_at=started
    )

    paths = collect_project(root)

    row = pd.read_parquet(paths.by_case).set_index("case_id").loc["J0014010-calage"]
    assert row["kind"] == "calibration"
    assert row["session_rel_dir"] == "sessions/J0014010-calage"
    assert pd.Timestamp(row["started_at"]) == pd.Timestamp(started)
    assert pd.Timestamp(row["ended_at"]) == pd.Timestamp("2026-10-01T09:00:00Z")
    assert row["duration_s"] == pytest.approx(3600.0)


def test_failed_case_relative_paths(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _plan(root, ["J0014010-base"])
    write_attempt(
        root,
        "runs/J0014010-base",
        status="failed",
        case_id="J0014010-base",
        site="J0014010",
        error=(
            "SolverError",
            f"See {root}/runs/J0014010-base/.hmp/scratch/mfsim.lst and /mnt/lab/dem.tif",
        ),
    )

    collect_project(root)

    expected = "See runs/J0014010-base/.hmp/scratch/mfsim.lst and <absolute path>"
    by_case = pd.read_parquet(root / "summary" / "by_case.parquet").set_index("case_id")
    assert by_case.loc["J0014010-base", "error_message"] == expected
    csv_rows = pd.read_csv(root / "summary" / "by_case.csv").set_index("case_id")
    assert csv_rows.loc["J0014010-base", "error_message"] == expected


RECIPES_TOML = """\
[sites]
table = "sites.csv"

[sites.recipes]
k_low = { file = "project.toml", set = { "flow.param.K.field.value" = 1e-5 } }
k_mid = "project.toml"
"""


def test_by_case_parameters(tmp_path: Path) -> None:
    root = tmp_path / "comparison"
    root.mkdir()
    (root / "project.toml").write_text(RECIPES_TOML, encoding="utf-8")
    _plan(root, ["nancon-k_low", "nancon-k_mid"])
    for recipe, k in (("k_low", 1e-5), ("k_mid", 5e-5)):
        seal_run(
            root,
            f"nancon-{recipe}",
            project=root.name,
            site="nancon",
            recipe=recipe,
            nse=None,
            window=None,
            parameters={"K": k, "Sy": 0.05, "thickness": 30.0},
        )

    collect_project(root)

    by_case = pd.read_csv(root / "summary" / "by_case.csv").set_index("case_id")
    # Not listed under [sites.summary] parameters: every global parameter is a column.
    assert by_case.loc["nancon-k_low", "K"] == pytest.approx(1e-5)
    assert by_case.loc["nancon-k_mid", "K"] == pytest.approx(5e-5)
    assert by_case.loc["nancon-k_mid", "Sy"] == pytest.approx(0.05)
    assert by_case.loc["nancon-k_low", "thickness"] == pytest.approx(30.0)
    assert by_case.loc["nancon-k_low", "overrides"] == "flow.param.K.field.value=1e-05"
    assert pd.isna(by_case.loc["nancon-k_mid", "overrides"])


def test_site_without_scored_run(tmp_path: Path) -> None:
    root = _project(tmp_path, summary_extra='best = "any"')
    seal_run(
        root,
        "J0014010-base",
        project=root.name,
        site="J0014010",
        recipe="base",
        nse=None,
        window=None,
    )
    _seal(root, "J0170000", "base", nse=0.81)

    collect_project(root)

    by_site = pd.read_csv(root / "summary" / "by_site.csv").set_index("site")
    assert pd.isna(by_site.loc["J0014010", "best_case"])
    assert by_site.loc["J0014010", "best_reason"] == (
        "no sealed run of J0014010 is scored: declare [metrics] window"
    )
    assert by_site.loc["J0170000", "best_case"] == "J0170000-base"
    assert pd.isna(by_site.loc["J0170000", "best_reason"])


COLLECT_REFUSALS = [
    pytest.param(
        {"exports": '[[sites.export]]\ntable = "by_case"\nformat = "gpkg"\n'},
        "gpkg",
        id="format a table cannot take",
    ),
    pytest.param(
        {"summary_extra": 'figures = ["piezometric_map"]'},
        "distribution, map",
        id="figure of a run",
    ),
    pytest.param({"summary_extra": 'figures = ["histogram"]'}, "histogram", id="unknown figure"),
]


@pytest.mark.parametrize(("project_options", "match"), COLLECT_REFUSALS)
def test_collect_refusals(tmp_path: Path, project_options: dict, match: str) -> None:
    root = _project(tmp_path, **project_options)
    _seal(root, "J0014010", "base", nse=0.81)

    with pytest.raises(SummaryError, match=match):
        collect_project(root)
    assert not (root / "summary").exists()


SUMMARY_REFUSALS = [
    pytest.param({"rank_by": "kling"}, "rank_by", id="rank_by not a metric of the rule"),
    pytest.param(
        {"metrics": ["nse"], "rank_by": "rmse"}, "rank_by.*metrics", id="rank_by not summarised"
    ),
    pytest.param({"metrics": ["nse", "bogus"]}, "bogus.*nse, kge", id="unknown summary metric"),
]


@pytest.mark.parametrize(("summary", "match"), SUMMARY_REFUSALS)
def test_summary_refusals(summary: dict, match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        SitesConfig.model_validate({"summary": summary})


CALIBRATION_WINDOWS = calibration_window(date(2010, 1, 1), date(2014, 12, 31))


def _evaluated_campaign(tmp_path: Path) -> tuple[Path, str]:
    """Seal one exploratory and one evaluated case of nancon."""
    project = _campaign(tmp_path)
    proj = hmp.open(project)
    proj.plan()
    seal_run(project, "nancon-base", site="nancon", recipe="base", nse=0.52)
    evaluated = seal_run(
        project,
        "nancon-k2e_5",
        site="nancon",
        recipe="k2e_5",
        nse=0.81,
        parameters={"K": 2e-5},
        calibrated_by=CalibratedBy(
            session_id="s-nancon",
            phase="steady_k",
            trial=2,
            session_status="completed",
            windows=CALIBRATION_WINDOWS,
        ),
    )
    write_session_dir(
        project,
        "nancon-k2e_5",
        session_id="s-nancon",
        case_id="nancon-k2e_5",
        site="nancon",
        trials=3,
        best_trial=2,
        best_sim_id=evaluated,
        best_rel_dir="runs/nancon-k2e_5",
    )
    proj.close()
    return project, evaluated


@pytest.mark.fast
def test_calibrated_labels() -> None:
    assert set(CALIBRATED_LABELS) == {"calibrated", "evaluated"}


@pytest.mark.fast
def test_best_run_is_evaluated(tmp_path: Path) -> None:
    project, evaluated = _evaluated_campaign(tmp_path)

    with hmp.open(project) as proj:
        assert proj.cases.set_index("case_id").loc["nancon-k2e_5", "label"] == "evaluated"
        best = proj.best_runs("nse", by="site")
        in_window = proj.best_runs("nse", by="site", label="calibrated")

    assert list(best["sim_id"]) == [evaluated]
    assert best.iloc[0]["label"] == "evaluated"
    assert in_window.empty


@pytest.mark.fast
def test_site_summary_evaluated_case(tmp_path: Path) -> None:
    project, _ = _evaluated_campaign(tmp_path)

    collect_project(project)

    by_site = pd.read_parquet(project / "summary" / "by_site.parquet").set_index("site")
    assert by_site.loc["nancon", "best_case"] == "nancon-k2e_5"


def test_summary_windows_are_scored_again_into_scores_parquet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hydromodpy.results.run.group import RunSet

    calls = []

    def fake_score(self, windows=None, metrics=None, months=None, station=None):
        calls.append((windows, metrics, months, len(self)))
        (name,) = windows
        return pd.DataFrame({"sim_id": ["a"], "window_name": [name], "value": [0.5]})

    monkeypatch.setattr(RunSet, "score", fake_score)
    extra = (
        "[[sites.summary.window]]\nname = 'summers'\nstart = '2016-01-01'\nmonths = [6, 7]\n"
        "[[sites.summary.window]]\nname = 'all'\n"
    )
    root = _project(tmp_path, summary_extra=extra)
    _plan(root, ["J0014010-base"])
    _seal(root, "J0014010", "base", nse=0.81, kge=0.70)
    paths = collect_project(root)
    assert calls == [
        ({"summers": ("2016-01-01", None)}, ["nse", "kge"], [6, 7], 1),
        ({"all": (None, None)}, ["nse", "kge"], None, 1),
    ]
    assert paths.scores == root / "summary" / "scores.parquet"
    assert list(pd.read_parquet(paths.scores)["window_name"]) == ["summers", "all"]


def test_a_collect_without_a_window_writes_no_scores(campaign: Path) -> None:
    assert collect_project(campaign).scores is None
    assert not (campaign / "summary" / "scores.parquet").exists()


@pytest.mark.parametrize(
    ("window", "match"),
    [
        ({"name": "w", "start": "last year"}, "not an ISO date"),
        ({"name": "w", "months": [13]}, "calendar months"),
        ({"start": "2016-01-01"}, "name"),
    ],
)
def test_a_summary_window_refuses_what_it_cannot_read(window: dict, match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        SitesConfig.model_validate({"summary": {"window": [window]}})


def test_window_scores_are_none_without_a_completed_run_or_when_scoring_raises(monkeypatch) -> None:
    import pandas as pd

    from hydromodpy.config.sites import SitesSummaryConfig
    from hydromodpy.project.launch.summary import _window_scores
    from hydromodpy.results.run.group import RunSet

    summary = SitesSummaryConfig.model_validate(
        {"window": [{"name": "w", "start": "2010-01-01", "end": "2012-12-31"}]}
    )
    none = pd.DataFrame({"kind": [], "status": [], "sim_id": []})
    assert _window_scores(None, none, summary) is None

    def refuse(self, *args, **kwargs):
        raise ValueError("no series")

    monkeypatch.setattr(RunSet, "score", refuse)
    done = pd.DataFrame({"kind": ["run"], "status": ["completed"], "sim_id": ["s0"]})
    assert _window_scores(None, done, summary) is None


@pytest.mark.fast
@pytest.mark.parametrize(
    ("by", "columns"),
    [
        ("site", ["site", "recipe"]),
        ("recipe", ["recipe", "site"]),
        (None, ["site", "recipe"]),
    ],
)
def test_best_runs_carry_the_other_of_site_and_recipe(
    tmp_path: Path, by: str | None, columns: list[str]
) -> None:
    project, evaluated = _evaluated_campaign(tmp_path)

    with hmp.open(project) as proj:
        best = proj.best_runs("nse", by=by)

    assert list(best["sim_id"]) == [evaluated]
    assert list(best.columns[: len(columns)]) == columns
    row = best.iloc[0]
    assert row["site"] == "nancon" and row["recipe"] == "k2e_5"
