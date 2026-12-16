"""The reports of a sealed run and of a calibration session.

What
----
:func:`report_run` writes the report page of a sealed run, and
:func:`report_session` the page of a calibration session. This is the one place
that joins the text (method, label, sheet titles, all read from ``phrases.toml``)
to the page engine of :mod:`hydromodpy.display.report`, which writes no phrase of
its own.

Why
---
A report reads what is on disk. It runs no model: ``hmp run`` does that. A session
report never writes the journal (``session.json``, ``trials.jsonl``,
``trial_series/``), so playing it again does not change what a reference reads.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

from hydromodpy.core.exceptions import ConfigError, DisplayError, ResultsError
from hydromodpy.core.logging import get_logger
from hydromodpy.display.output import write
from hydromodpy.display.overview.location import card_run_dir
from hydromodpy.display.presets import PRESETS as FIGURE_PRESETS
from hydromodpy.display.render import render
from hydromodpy.display.report.engine import write_pages
from hydromodpy.display.report.pages import (
    draw_report_figures,
    report_request,
    run_blocks,
    session_blocks,
    sheet_blocks,
)
from hydromodpy.display.report.presets import (
    PRESETS,
    REPORT_FIGURES,
    ReportTexts,
    preset_figures,
)
from hydromodpy.display.request import expand
from hydromodpy.display.theme import get_theme
from hydromodpy.results.method import label_text, method_text
from hydromodpy.results.record.label import label_of
from hydromodpy.results.record.manifest import is_sealed, read_seal
from hydromodpy.results.run.view import Run, open_run_dir
from hydromodpy.results.session.summary import (
    NETWORK_VARIABLE,
    calibrated_variables,
    session_summary,
    summary_rows,
)
from hydromodpy.results.session.view import Session
from hydromodpy.results.storage.contract import (
    RUN_FIGURES_DIRNAME,
    RUN_REPORT_DIRNAME,
)
from hydromodpy.schema.phrases import keys, phrase

logger = get_logger(__name__)

LANG = "en"
"""The language of the report text."""

SESSION_FIGURES: tuple[str, ...] = (
    "calibration_progress",
    "parameter_trace",
    "parameter_distribution",
    "calibration_landscape",
)
"""The figures of the session itself, drawn under ``sessions/<s>/figures/``."""

BEST_RUN_FIGURES: dict[str, tuple[str, ...]] = {
    "lake_level": ("lake_stage",),
    "discharge": ("hydrograph", "scatter_one_to_one"),
    NETWORK_VARIABLE: ("network_agreement", "downslope_distance"),
}
"""Figures of the promoted best run, by calibrated variable."""


def regen_run(ref: str, *, workspace: str | Path, what: str = "all") -> list[Path]:
    """Write again what the ledgers of one run record: exports, figures or both.

    *what* is ``exports``, ``figures`` or ``all``. ``all`` writes what each ledger
    holds and stops only on a run with nothing recorded, with a
    :class:`~hydromodpy.core.exceptions.ResultsError`. Returns the files written.
    """
    from hydromodpy.display.catalog_figures import regen_figures
    from hydromodpy.project.api import open as open_path
    from hydromodpy.results.exporters.request import regen_exports, run_export_target
    from hydromodpy.results.ledger import Ledger
    from hydromodpy.results.storage.contract import RUN_EXPORTS_DIRNAME, RUN_FIGURES_DIRNAME

    with open_path(workspace).store as catalog:
        sid = catalog.resolve(ref)
        run_dir = Path(catalog.run_dir_for(sid))
        holds = {
            name: bool(Ledger.read(run_dir / folder).entries)
            for name, folder in (("exports", RUN_EXPORTS_DIRNAME), ("figures", RUN_FIGURES_DIRNAME))
        }
        if what == "all" and not any(holds.values()):
            raise ResultsError(f"{run_dir.name} records no export and no figure to write again.")
        written: list[Path] = []
        if what == "exports" or (what == "all" and holds["exports"]):
            written += regen_exports(catalog, sid, run_export_target(catalog, sid))
    if what == "figures" or (what == "all" and holds["figures"]):
        written += regen_figures(ref, workspace=workspace)
    return written


def report_run(
    run_dir: str | Path,
    *,
    preset: str = "research",
    overview_dir: str | Path | None = None,
    station: str | None = None,
    strict: bool = False,
    today: date | None = None,
) -> Path:
    """Write the report of the sealed run at *run_dir* and return its first page.

    ``research`` writes ``report/`` with three levels. ``management`` writes the
    one-page sheet ``report/sheet/index.html``. Figures the preset names
    and the run lacks are drawn with the theme the run sealed. The view of
    the data is the card of the same site, the latest run of the project that
    drew it, unless *overview_dir* names a run.

    Raises
    ------
    ConfigError
        When the run is not sealed, the preset is unknown, or *overview_dir* is
        the overview of another site.
    DisplayError
        With ``strict=True``, when a required figure is missing after the pages
        are written.
    """
    directory = Path(run_dir)
    if preset not in PRESETS:
        raise ConfigError(f"preset {preset!r} is not one of {', '.join(sorted(PRESETS))}")
    if not is_sealed(directory):
        raise ConfigError(f"run {directory.name} is not sealed; a report reads a sealed run")
    day = datetime.now(UTC).date() if today is None else today
    chosen = PRESETS[preset]
    run = open_run_dir(directory)
    overview = _overview_of(run, directory, overview_dir)

    label = label_of(read_seal(directory), directory)
    titles = {key: phrase("report", key, LANG) for key in keys("report")}
    texts = ReportTexts(
        method=method_text(directory, lang=LANG, today=day),
        label=label_text(label, lang=LANG, today=day),
        titles=titles,
    )

    skipped: dict[str, str] = {}
    draw_report_figures(run, preset_figures(chosen), station, skipped)
    if preset == "management":
        out = directory / RUN_REPORT_DIRNAME / "sheet"
        blocks = sheet_blocks(run, texts=texts, station=station)
    else:
        out = directory / RUN_REPORT_DIRNAME
        blocks = run_blocks(run, overview=overview, texts=texts, station=station, preset=chosen)
    page = write_pages(
        out,
        title=f"{run.name or directory.name}",
        subtitle=str(run.site or ""),
        blocks=blocks,
        levels=chosen.levels,
        lang=LANG,
        label=label.label,
        rendered=day,
        preset=preset,
        words={
            "eyebrow": titles["page_eyebrow"],
            "contents": titles["page_contents"],
            "figure_missing": titles["figure_missing"],
        },
        reasons=skipped,
    )
    written = json.loads((out / "report.json").read_text(encoding="utf-8"))
    held = written.get("figures", {})
    missing = [name for name in written["missing"] if held.get(name, {}).get("required", True)]
    if strict and missing:
        raise DisplayError(
            f"report of run {directory.name} misses required figure(s): {', '.join(missing)}"
        )
    return page


def report_session(session_dir: str | Path, *, today: date | None = None) -> Path:
    """Write ``sessions/<s>/report/`` and ``sessions/<s>/figures/``, return the first page.

    The ``SESSION_FIGURES`` are drawn from the session, and the figures of the
    promoted best run of each case. A figure that does not fit this session (too
    few parameters, a degenerate surface, a run with no gauge) is skipped with its reason
    in the log. A best run that does not open is named in the table of the cases, with
    the reason, and the page is written without its figures. Nothing the journal holds
    is written.
    """
    directory = Path(session_dir)
    day = datetime.now(UTC).date() if today is None else today
    session = Session(directory)
    summary = session_summary(session)
    figures_dir = directory / RUN_FIGURES_DIRNAME
    figures_dir.mkdir(parents=True, exist_ok=True)

    skipped: list[str] = []
    drawn = _draw(session, SESSION_FIGURES, figures_dir, skipped)
    names = tuple(
        dict.fromkeys(
            name
            for variable in calibrated_variables(session.config)
            for name in BEST_RUN_FIGURES.get(variable, BEST_RUN_FIGURES["discharge"])
        )
    )
    cases, best_runs = _cases(session)
    best_figures: list[Path] = []
    for case_id, best in best_runs.items():
        prefix = "" if len(cases) == 1 else f"{case_id}_"
        best_figures += _draw(best, names, figures_dir, skipped, prefix=prefix).values()
    if skipped:
        # A skipped figure is no failure: the page shows every figure that did draw.
        logger.warning("session report: skipped %d figure(s): %s", len(skipped), "; ".join(skipped))
    descriptor = session.descriptor
    return write_pages(
        directory / RUN_REPORT_DIRNAME,
        title=f"Calibration session {session.name}",
        subtitle=descriptor.session_id,
        blocks=session_blocks(
            session,
            summary_rows=summary_rows(summary),
            figures=list(drawn.values()),
            cases=cases,
            best_figures=best_figures,
        ),
        levels=PRESETS["research"].levels,
        lang=LANG,
        rendered=day,
        preset="research",
    )


def _overview_of(run: object, run_dir: Path, overview_dir: str | Path | None) -> object | None:
    """Return the run that drew the card of the same site, or None when there is none."""
    site = getattr(run, "site", None)
    if overview_dir is None:
        if site is None or run_dir.parent.name != "runs":
            return None
        found = card_run_dir(run_dir.parent.parent, str(site))
        return open_run_dir(found) if found is not None else None
    chosen = Path(overview_dir)
    if not is_sealed(chosen):
        raise ConfigError(f"overview {chosen.name} is not sealed; give the run of hmp run")
    overview = open_run_dir(chosen)
    if site is not None and overview.site != site:
        raise ConfigError(
            f"overview {chosen.name} is the overview of site {overview.site}, "
            f"and run {run_dir.name} is of site {site}"
        )
    return overview


def _cases(session: Session) -> tuple[list[dict[str, str]], dict[str, object]]:
    """Return one row per case of the session and the best run of each case that opens.

    A best run that does not open is no failure: its row says why, and the page
    goes on without its figures.
    """
    sites = {case_id: case.site for case_id, case in session.descriptor.cases.items()}
    note = ""
    try:
        runs = session.best_by_case
    except Exception as exc:  # an unreadable best run: the page says why and goes on
        logger.warning("session report: best run of %s not opened (%s)", session.name, exc)
        runs, note = {}, f"best run not opened: {exc}"
    rows = [
        {
            "case": case_id,
            "site": str(site or ""),
            "best_run": "" if runs.get(case_id) is None else str(runs[case_id].name),
            "note": note
            or ("" if runs.get(case_id) is not None else "no best run held for this case"),
        }
        for case_id, site in sites.items()
    ]
    return rows, {case_id: run for case_id, run in runs.items() if run is not None}


def _draw(
    subject: Session | Run,
    stems: tuple[str, ...],
    figures_dir: Path,
    skipped: list[str],
    *,
    prefix: str = "",
) -> dict[str, Path]:
    """Draw each report figure of *stems* from *subject*; a figure that fails is skipped."""
    drawn: dict[str, Path] = {}
    theme = get_theme("default")
    for stem in stems:
        try:
            request = (
                report_request(stem, subject) if isinstance(subject, Run) else REPORT_FIGURES[stem]
            )
            figure = expand(request.model_copy(update={"name": f"{prefix}{stem}"}), FIGURE_PRESETS)
            paths = write(render(figure, subject, theme=theme), figure, None, figures_dir, theme)
        except Exception as exc:  # the figure says why it does not fit; the report goes on
            skipped.append(f"{stem}: {exc}")
            continue
        drawn[stem] = paths[0]
    return drawn


__all__ = (
    "BEST_RUN_FIGURES",
    "SESSION_FIGURES",
    "report_run",
    "report_session",
)
