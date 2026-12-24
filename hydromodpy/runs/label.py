"""How far a run can be trusted, in one word and one reason.

- `failed`: it never completed. A solve that does not converge fails, so it is here too.
- `exploratory`: it completed. Nothing says that its parameters are the right ones.
- `calibrated`: its parameters come from a finished calibration.
- `evaluated`: calibrated, then scored on days the calibration never saw (split sample).

The label is computed each time it is read, from what the run measured. A defect found in the version
that wrote the run takes it back to `exploratory` without anyone touching its folder.
A water budget that does not close and a parameter stuck on a bound are said beside the label: they do
not change it, because how much of an error is too much depends on the question.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal

import numpy as np

from hydromodpy.runs.folder import sealed
from hydromodpy.runs.options import RunOptions
from hydromodpy.runs.run import Run

Name = Literal["failed", "exploratory", "calibrated", "evaluated"]


@dataclass(frozen=True)
class Label:
    """The label of a run, and why it has it.

    Parameters
    ----------
    name : Name
        One of "failed", "exploratory", "calibrated" or "evaluated".
    reason : str
        Why the run has this label, in words.
    """

    name: Name
    reason: str


def label(run: Run) -> Label:
    """The label of a run today.

    Parameters
    ----------
    run : Run
        Run to label.

    Returns
    -------
    Label
        Label and its reason, with the budget and bound remarks.
    """
    if not sealed(run.path):
        why = run.outcome()["error"]
        return Label("failed", f"the run is {run.status}" + (f": {why}" if why else ""))
    found = _known_defect(run) or _from_calibration(run)
    asides = [text for text in (_budget(run), _bounds(run)) if text]
    return Label(found.name, "; ".join([found.reason, *asides]))


def _known_defect(run: Run) -> Label | None:
    """`exploratory` when the version of the run wrote wrong numbers in something it holds.

    Parameters
    ----------
    run : Run
        Sealed run.

    Returns
    -------
    Label | None
        Label, None when no known defect touches what the run holds.
    """
    if not run.changes.defects:
        return None
    version = run.provenance()["hydromodpy"]["version"]
    held = {*run.fields()["field"], *run.tables(), *run.series_names()}
    known = [d for d in run.changes.defects_of(version) if held & set(d.variables)]
    if not known:
        return None
    what = ", ".join(f"{d.what} ({', '.join(d.variables)})" for d in known)
    return Label("exploratory", f"HydroModPy {version} is known to be wrong here: {what}")


def _from_calibration(run: Run) -> Label:
    """What the calibration that gave the parameters says, and the scores on other days.

    The fact `calibration` of the seal reads `{session, status, windows: [[first, last]...], cost,
    at_bounds: [names]}`, with ISO dates.

    Parameters
    ----------
    run : Run
        Sealed run.

    Returns
    -------
    Label
        Label given by the calibration of its parameters and by its scores.
    """
    facts = run.manifest()["facts"]
    if (step := facts.get("until")) is not None:
        return Label("exploratory", f"it stopped after the step {step}, nothing was solved")
    made = facts.get("calibration")
    if made is None and "trial" in facts:
        one = facts["trial"]
        return Label(
            "exploratory",
            f"trial {one['trial']} of the calibration {one['session']}, promoted by hand",
        )
    if made is None:
        return Label("exploratory", "its parameters come from no calibration")
    session = made["session"]
    if made["status"] != "completed":
        return Label("exploratory", f"the calibration {session} ended {made['status']}")
    fitted = [(date.fromisoformat(a), date.fromisoformat(b)) for a, b in made["windows"]]
    if not fitted and made["cost"] is None:
        return Label("exploratory", f"the calibration {session} scored nothing")
    came = f"its parameters come from the calibration {session}"
    for first, last in _scored(run):
        # one shared day is enough to make the score a part of the fit
        if fitted and all(last < a or b < first for a, b in fitted):
            return Label("evaluated", f"{came}, scored on {first} to {last}, days it never saw")
    return Label("calibrated", came)


def _scored(run: Run) -> list[tuple[date, date]]:
    """The windows a score of the run was computed on.

    Parameters
    ----------
    run : Run
        Sealed run.

    Returns
    -------
    list[tuple[date, date]]
        First and last day of each scored window, sorted.
    """
    if "metrics" not in run.tables():
        return []
    rows = run.table("metrics")
    rows = rows[rows["n_samples"] > 0].dropna(subset=["window_start", "window_end"])
    pairs = rows[["window_start", "window_end"]].drop_duplicates()
    return sorted(tuple(pair) for pair in pairs.itertuples(index=False))


def budget_error(run: Run) -> float | None:
    """The largest error of the water budget over the run, %, None when no solver gave one.

    Parameters
    ----------
    run : Run
        Run whose `checks` table is read.

    Returns
    -------
    float | None
        Largest absolute percent discrepancy, in %, None when no solver gave one.
    """
    if "checks" not in run.tables():
        return None
    rows = run.table("checks")
    values = rows.loc[rows["name"].str.endswith("percent_discrepancy"), "value"].abs()
    return None if values.empty else float(np.max(values))


def _limit_of(run: Run) -> float:
    """`[run] budget_warning` of the project the run played, %.

    Parameters
    ----------
    run : Run
        Run whose configuration is read.

    Returns
    -------
    float
        Budget warning limit, in %.
    """
    written = run.config().get("run", {}).get("budget_warning")
    return RunOptions.model_fields["budget_warning"].default if written is None else float(written)


def _budget(run: Run) -> str | None:
    """Say that the water budget is off.

    Parameters
    ----------
    run : Run
        Sealed run.

    Returns
    -------
    str | None
        Sentence, None when the error is within the limit or unknown.
    """
    error = budget_error(run)
    if error is None or error <= _limit_of(run):
        return None
    return f"its water budget is off by {error:.3g} %"


def _bounds(run: Run) -> str | None:
    """Say which parameters ended on a calibration bound.

    Parameters
    ----------
    run : Run
        Sealed run.

    Returns
    -------
    str | None
        Sentence, None when no parameter did.
    """
    stuck = run.manifest()["facts"].get("calibration", {}).get("at_bounds")
    return f"{', '.join(stuck)} ended on a bound of the calibration" if stuck else None
