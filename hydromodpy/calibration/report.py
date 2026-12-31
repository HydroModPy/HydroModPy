"""What a session found, in words: the values, how sure they are, and what to be careful about."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .targets import MEAN_RECHARGE

STATUS = {
    "running": "The search is running.",
    "completed": "Every phase ended by its own rule.",
    "partial": "The search did NOT converge: a phase stopped before its own rule was met.",
    "unrecorded": "Every phase ended by its own rule, but a run could not be made. The same "
    "command tries again.",
    "aborted": "The search was stopped. The same command goes on from the trials that ended.",
    "failed": "The search failed.",
}


# %% the report
def report_of(document: Mapping[str, Any]) -> str:
    """The report of a session, in Markdown.

    Parameters
    ----------
    document : Mapping[str, Any]
        Content of session.json, from `calibration.journal.Journal`.

    Returns
    -------
    str
        The report as Markdown text.
    """
    status = document["status"]
    if status == "partial" and all(p["status"] == "completed" for p in document["phases"]):
        status = "unrecorded"
    lines = ["# Calibration", "", STATUS[status]]
    if document.get("error"):
        lines += ["", document["error"]]
    best = document.get("best")
    if best:
        lines += ["", "## Values found", "", *_values(best, document.get("phases", []))]
    for phase in document.get("phases", []):
        lines += ["", f"## Phase {phase['name']}", "", *_phase(phase)]
    if document.get("warnings"):
        lines += ["", "## To be careful about", ""]
        lines += [f"- {text}" for text in document["warnings"]]
    if document.get("fixed"):
        lines += ["", "## Parameters that were not fitted", "", "| key | value |", "|---|---|"]
        lines += [f"| {key} | {_number(value)} |" for key, value in document["fixed"].items()]
    if document.get("runs"):
        lines += ["", "## Runs kept", ""]
        lines += [f"- `runs/{name}`: {what}" for name, what in document["runs"].items()]
    return "\n".join(lines) + "\n"


# %% the values found
def _number(value: Any) -> str:
    """Format a value for the report.

    Parameters
    ----------
    value : Any
        Number, text or None.

    Returns
    -------
    str
        Number with 4 significant digits, `none` for None, else its text.
    """
    if isinstance(value, float) or (isinstance(value, int) and not isinstance(value, bool)):
        return f"{value:.4g}"
    return "none" if value is None else str(value)


def _widths(phases: list[Mapping[str, Any]]) -> dict[tuple[str | None, str], Mapping[str, Any]]:
    """The width of each unknown, the last phase that looked for it counts.

    Parameters
    ----------
    phases : list[Mapping[str, Any]]
        Phases of the session document. Set in `calibration.report.report_of`.

    Returns
    -------
    dict[tuple[str | None, str], Mapping[str, Any]]
        (site, parameter) -> width, the site is None for a phase without sites.
    """
    found = {}
    for phase in phases:
        for site, row in (phase.get("sites") or {None: phase}).items():
            for name, width in ((row.get("uncertainty") or {}).get("widths") or {}).items():
                found[site, name] = width
    return found


def _values(best: Mapping[str, Any], phases: list[Mapping[str, Any]]) -> list[str]:
    """Write the tables of the values found.

    Parameters
    ----------
    best : Mapping[str, Any]
        Entry `best` of the session document. Set in `calibration.report.report_of`.
    phases : list[Mapping[str, Any]]
        Phases of the session document. Set in `calibration.report.report_of`.

    Returns
    -------
    list[str]
        Lines of Markdown.
    """
    widths = _widths(phases)
    lines = []
    if best["values"]:
        lines += ["| parameter | value | from | to |", "|---|---|---|---|"]
        for name, value in best["values"].items():
            width = widths.get((None, name)) or {}
            known = width.get("kind", "none") != "none"
            ends = (_number(width[end]) if known else "" for end in ("low", "high"))
            lines.append(f"| {name} | {_number(value)} | {' | '.join(ends)} |")
    if len(best["cases"]) > 1:
        names = list(next(iter(best["cases"].values()))["values"])
        lines += [""] if lines else []
        lines += [f"| site | {' | '.join(names)} |", "|---" * (len(names) + 1) + "|"]
        for site, case in best["cases"].items():
            lines.append(f"| {site} | {' | '.join(_number(v) for v in case['values'].values())} |")
    return [*lines, "", "Values are in SI units."]


STREAMS = {
    "D_so": "from the simulated streams to the mapped ones, m",
    "D_os": "from the mapped streams to the simulated ones, m",
    MEAN_RECHARGE: "mean recharge, m/s: the streams tell the ratio of the conductivity to it",
}
"""What the report says of a network, among the numbers trials.jsonl holds."""


# %% misfits, failures and starts
def _parts(parts: Mapping[str, Any]) -> list[str]:
    """The misfit of each target, and what is behind it.

    Parameters
    ----------
    parts : Mapping[str, Any]
        Name of each part of the cost -> its value. Set in `calibration.report.report_of`.

    Returns
    -------
    list[str]
        Lines of Markdown.
    """
    lines = []
    for name, value in parts.items():
        target, _, part = name.partition(".")
        if part and f"{target}.{MEAN_RECHARGE}" in parts:
            if part not in STREAMS:
                continue
            name = f"{target}, {STREAMS[part]}"
        lines.append(f"- {name}: {_number(value)}")
    return lines


def _failures(failed: Mapping[Any, str | None]) -> list[str]:
    """Why trials failed, each reason once with the first trial it stopped.

    Parameters
    ----------
    failed : Mapping[Any, str | None]
        Number of each failed trial -> its error, None when it has none. Set in
        `calibration.report.report_of`.

    Returns
    -------
    list[str]
        One sentence per reason.
    """
    first: dict[str, Any] = {}
    for number, error in failed.items():
        first.setdefault(error or "its cost is not a finite number", number)
    return [f"Trial {number} failed: {why}." for why, number in first.items()]


def _starts(phase: Mapping[str, Any]) -> list[str]:
    """Where each start of a phase ended, as a table, when it played several.

    Parameters
    ----------
    phase : Mapping[str, Any]
        Phase of the session document. Set in `calibration.report._phase`.

    Returns
    -------
    list[str]
        Lines of Markdown, empty for one start.
    """
    rows = phase.get("starts")
    if not rows:
        return []
    names = list(rows[0]["from"])
    lines = [
        "",
        f"The search was played from {len(rows)} starts.",
        "",
        f"| start | {' | '.join(f'{n} from' for n in names)} | {' | '.join(names)} | cost | trials |",
        "|---" * (2 * len(names) + 3) + "|",
    ]
    for k, row in enumerate(rows, 1):
        first = [_number(row["from"][n]) for n in names]
        if row["values"] is None:
            ended = [*([""] * len(names)), f"no answer, {row['error']}", ""]
        else:
            stopped = "" if row["settled"] else ", did NOT converge"
            ended = [_number(row["values"][n]) for n in names]
            ended += [_number(row["cost"]), f"{row['trials'][0]} to {row['trials'][1]}{stopped}"]
        lines.append(f"| {k} | {' | '.join([*first, *ended])} |")
    return [*lines, ""]


def _good(phase: Mapping[str, Any]) -> list[str]:
    """The values of the trials that are as good as the best one, in one sentence.

    Parameters
    ----------
    phase : Mapping[str, Any]
        Phase of the session document. Set in `calibration.report._phase`.

    Returns
    -------
    list[str]
        One sentence, none when the best trial is alone.
    """
    good = phase.get("good")
    if not good:
        return []
    ranges = ", ".join(
        f"{name} from {_number(low)} to {_number(high)}"
        for name, (low, high) in good["ranges"].items()
    )
    return [
        f"{good['trials']} trials cost at most {100 * good['share']:g} % more than the best one, "
        f"with {ranges}. The search did not try every value, so values outside may be as good"
    ]


def why_not_completed(document: Mapping[str, Any]) -> str:
    """Why a session is not completed, in one line for the terminal.

    Parameters
    ----------
    document : Mapping[str, Any]
        Content of session.json, from `calibration.journal.Journal`.

    Returns
    -------
    str
        The searches that stopped too early, else the runs that could not be made.
    """
    each = []
    for phase in document["phases"]:
        each += [
            (phase["name"] if site is None else f"{phase['name']} of {site}", row)
            for site, row in (phase.get("sites") or {None: phase}).items()
        ]
    early = [
        f"{name} did NOT converge in {row['trials']} trials"
        + (f", {row['says']}" if row["says"] else "")
        for name, row in each
        if row["status"] == "partial"
    ]
    if any(row["status"] == "partial" and row["trials"] >= row["max_trials"] for _, row in each):
        early[-1] += ". Raise max_trials to go on"
    if early:
        return "; ".join(early)
    lost = [
        f"{run} could not be made ({why})"
        for _, row in each
        for run, why in (row.get("unrecorded") or {}).items()
    ]
    return (
        "every search ended by its own rule, but the run "
        + ", ".join(lost)
        + ". The same command tries again"
    )


# %% one phase
def _phase(phase: Mapping[str, Any]) -> list[str]:
    """Write the section of one phase, or of one of its sites.

    Parameters
    ----------
    phase : Mapping[str, Any]
        Phase of the session document, or the entry of one of its sites. Set in
        `calibration.report.report_of`.

    Returns
    -------
    list[str]
        Lines of Markdown.
    """
    if phase["status"] == "skipped":
        return [f"Not played: {phase['says']}."]
    if "sites" in phase:
        ended = sum(row["status"] == "completed" for row in phase["sites"].values())
        lines = [
            f"{len(phase['sites'])} sites searched one by one, {ended} ended by their own rule."
        ]
        for site, row in phase["sites"].items():
            lines += ["", f"### {site}", "", *_phase(row)]
        return lines
    best = phase["best"]
    state = "ended by its own rule" if phase["status"] == "completed" else "did NOT converge"
    lines = [
        f"{phase['method']} {state} after {phase['trials']} trials"
        + (f", {len(phase['failed'])} of them failed" if phase["failed"] else "")
        + f". The best one is trial {best['trial']}, of cost {_number(best['cost'])}."
    ]
    lines += _failures(phase["failed"])
    if phase["says"]:
        lines.append(f"{phase['says'][0].upper()}{phase['says'][1:]}.")
    lines += _starts(phase)
    if best["at_bounds"]:
        lines.append(
            f"{', '.join(best['at_bounds'])} ended on a bound: the best value may be outside."
        )
    if best["parts"]:
        lines += ["", *_parts(best["parts"])]
    if phase.get("laws"):
        lines += ["", *(f"- {law}" for law in phase["laws"])]
    said = [*((phase.get("uncertainty") or {}).get("sentences") or []), *_good(phase)]
    return [*lines, *([""] if said else []), *(f"- {text}" for text in said)]
