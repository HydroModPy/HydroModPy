"""The figures of a calibration session: the search, its landscape, its root, the values, the fit.

A session (`hydromodpy.calibration.open_session`) keeps every trial in `trials.jsonl` and what was
found in `session.json`; `calibration/report.py` says what each part means and
`calibration/uncertainty.py` gives the widths. These figures read the session folder only: the
trials as a table (`session.trials()`), the simulated series of a trial (`session.series(trial)`),
the bounds and the scale of a search in the `parameters` of its phase, and the project the session
ran, in its `config.toml`, which holds the targets and the calibration and check periods. Every
figure reads the same phase, the last one of the session, and says its name in its title; a phase
that searched one site at a time asks for `site`.

A trial is "good" when its values lie inside the interval the uncertainty found for the kept trial,
or, when no width was found, when its cost stays within `good_cost_share` of the best cost. The same
trials are ringed on the landscape, banded on the fitted series and counted in the histograms.
"""

from __future__ import annotations

import math
import tomllib
from importlib.metadata import version
from typing import Annotated, Literal

import numpy as np
import pandas as pd
from matplotlib.colors import LogNorm, Normalize
from matplotlib.figure import Figure
from matplotlib.ticker import MaxNLocator

from hydromodpy.calibration.journal import Session
from hydromodpy.calibration.targets import OBSERVED
from hydromodpy.errors import DisplayError, NotFoundError
from hydromodpy.model.properties import BOUNDS, CONDUCTIVITY_IDS
from hydromodpy.options import expert

from . import theme
from .quantities import colour_map, shown, written_unit
from .timeseries import middle_of, steps

Phase = Annotated[str | None, "name of a phase of the session, the last one when unset"]
Site = Annotated[
    str | None,
    "site of a phase that searched one site at a time, refused with the list of the sites when missing",
]
Against = Annotated[
    Literal["value", "ratio"],
    "x axis of a root search: the searched value, or the value over the mean recharge of each trial",
]
GoodShare = Annotated[
    float,
    "a trial is good within this share of the best cost, when the phase found no interval",
    expert(ge=0.0, unit="-"),
]


# -- the session read as tables ----------------------------------------------------------------


def phases_of(session: Session) -> list[dict]:
    """The phase rows of the session document, in the order they ran.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.

    Returns
    -------
    list[dict]
        Phase rows in the order they ran.
    """
    return list(session.document.get("phases") or [])


def phase_of(session: Session, phase: str | None, site: str | None = None) -> dict:
    """Give the row of one phase of a session, checked for its site.

    The phase is the one named, else the last one. It is refused when it played no trial.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.
    phase : str | None
        Name of a phase of the session, None for the last one.
    site : str | None, optional
        Site of a phase that searched one site at a time.

    Returns
    -------
    dict
        Row of the phase.

    Raises
    ------
    DisplayError
        When the phase is unknown or played no trial, or the site is missing or unknown.
    """
    rows = phases_of(session)
    if phase is None:
        if not rows:
            raise DisplayError(
                f"{session.name} has no phase yet, there is nothing to draw", code="E700"
            )
        row = rows[-1]
    else:
        for one in rows:
            if one["name"] == phase:
                row = one
                break
        else:
            known = ", ".join(one["name"] for one in rows) or "none"
            raise DisplayError(
                f"{session.name} has no phase {phase!r}, its phases are {known}", code="E700"
            )
    if "parameters" not in row:
        ran = ", ".join(one["name"] for one in rows if "parameters" in one) or "none"
        raise DisplayError(
            f"the phase {row['name']} was {row.get('status', 'skipped')} "
            f"({row.get('says', 'it played no trial')}), the phases that ran are {ran}",
            code="E700",
        )
    sites = list(row["sites"]) if "sites" in row else list(session.document.get("sites") or [])
    if "sites" in row and site is None:
        raise DisplayError(
            f"the phase {row['name']} searched one site at a time, name one with site=: "
            + ", ".join(map(str, sites)),
            code="E700",
        )
    if site is not None and site not in sites:
        raise DisplayError(
            f"the phase {row['name']} has no site {site!r}, its sites are "
            + ", ".join(map(str, sites)),
            code="E700",
        )
    return row


def phase_title(row: dict, session: Session | None = None) -> str:
    """The name of a phase, with its status when it did not end by its own rule.

    Parameters
    ----------
    row : dict
        Row of a phase in the session document. From `figures.calibration.phase_of` or set in
        `figures.calibration.calibration_progress`.
    session : Session | None, optional
        Calibration session, from `calibration.journal.open_session`, read for the status of a row
        without one.

    Returns
    -------
    str
        Name of the phase, followed by its status when it is not "completed".
    """
    status = row.get("status") or (session.status if session is not None else "running")
    return row["name"] if status == "completed" else f"{row['name']} ({status})"


def _scored(session: Session, name: str, site: str | None = None) -> pd.DataFrame:
    """The trials of one phase that gave a score, in the order of their numbers.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.
    name : str
        Name of the phase. From `figures.calibration.phase_of` or set in
        `figures.calibration.calibration_progress_table`.
    site : str | None, optional
        Site to keep, None for all the trials of the phase.

    Returns
    -------
    pd.DataFrame
        Trials with a cost and no error, sorted by trial number.
    """
    table = session.trials()
    one = table[table["phase"] == name]
    if site is not None and "site" in one.columns and one["site"].notna().any():
        one = one[one["site"].astype(str) == str(site)]
    one = one[one["error"].isna() & one["cost"].notna()]
    return one.sort_values("trial").reset_index(drop=True)


def trials_of(session: Session, phase: str | None = None, site: str | None = None) -> pd.DataFrame:
    """The trials of one phase that gave a score, values in SI, the last phase when None.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.
    phase : str | None, optional
        Name of a phase of the session, None for the last one. From `figures.calibration.phase_of`.
    site : str | None, optional
        Site of a phase that searched one site at a time.

    Returns
    -------
    pd.DataFrame
        One row per trial with a score, parameter values in SI.

    Raises
    ------
    DisplayError
        When the phase or the site is refused, or no trial gave a score.
    """
    row = phase_of(session, phase, site)
    one = _scored(session, row["name"], site if "sites" in row else None)
    if one.empty:
        raise DisplayError(
            f"no trial of the phase {row['name']} gave a score, there is nothing to draw",
            code="E700",
        )
    return one


def bounds_of(phase: dict) -> dict[str, tuple[float, float, str]]:
    """The bounds of the search of a phase and its scale, per parameter, in SI.

    Parameters
    ----------
    phase : dict
        Row of one phase in the session document, from `figures.calibration.phase_of`.

    Returns
    -------
    dict[str, tuple[float, float, str]]
        (low, high, scale) of each parameter, bounds in SI.
    """
    return {name: (p["low"], p["high"], p["scale"]) for name, p in phase["parameters"].items()}


def widths_of(phase: dict) -> dict[str, dict]:
    """The width found for each parameter of a phase, `low` and `high` in SI, null when unbounded.

    Parameters
    ----------
    phase : dict
        Row of one phase in the session document, from `figures.calibration.phase_of`.

    Returns
    -------
    dict[str, dict]
        Width of each parameter with `low` and `high` in SI, None when unbounded.
    """
    return (phase.get("uncertainty") or {}).get("widths") or {}


def _usable_one(width: dict | None) -> bool:
    """Whether a width constrains anything: a null end leaves its side open.

    Parameters
    ----------
    width : dict | None
        Width of one parameter, from `figures.calibration.widths_of`, or None.

    Returns
    -------
    bool
        True when at least one end is set.
    """
    return (
        width is not None
        and width.get("kind") != "none"
        and (width.get("low") is not None or width.get("high") is not None)
    )


def good_mask(table: pd.DataFrame, widths: dict, good_cost_share: float = 0.1) -> np.ndarray:
    """Whether each trial is good: inside the interval found for every parameter that got one.

    When no width was found, the trials whose cost stays within `good_cost_share` of the best one are
    the good ones.

    Parameters
    ----------
    table : pd.DataFrame
        Trials, one column per parameter and a column `cost`. From `figures.calibration.trials_of`.
    widths : dict
        Width of each parameter, from `figures.calibration.widths_of`.
    good_cost_share : float, optional
        Share of the best cost within which a trial is good, when the phase found no interval.

    Returns
    -------
    np.ndarray
        Boolean array, one value per trial.
    """
    mask = np.ones(len(table), dtype=bool)
    if any(_usable_one(width) for width in widths.values()):
        for name, width in widths.items():
            if name not in table.columns or not _usable_one(width):
                continue
            values = pd.to_numeric(table[name], errors="coerce").to_numpy(float)
            if width.get("low") is not None:
                mask &= values >= float(width["low"])
            if width.get("high") is not None:
                mask &= values <= float(width["high"])
        return mask
    cost = table["cost"].to_numpy(float)
    best = float(np.min(cost))
    return cost <= best + good_cost_share * abs(best)


def good_label(widths: dict, good_cost_share: float = 0.1) -> str:
    """What the legend says of the good trials.

    Parameters
    ----------
    widths : dict
        Width of each parameter, from `figures.calibration.widths_of`.
    good_cost_share : float, optional
        Share of the best cost, written in the label when no interval was found.

    Returns
    -------
    str
        Legend text of the good trials.
    """
    if any(_usable_one(width) for width in widths.values()):
        return "inside the intervals"
    return f"within {good_cost_share:.0%} of the best cost"


def _with(
    table: pd.DataFrame, phase: dict, names: list[str], good_cost_share: float
) -> pd.DataFrame:
    """The columns a figure draws, with the kept trial and the good ones flagged.

    Parameters
    ----------
    table : pd.DataFrame
        Trials of the phase, from `figures.calibration.trials_of`.
    phase : dict
        Row of one phase in the session document, from `figures.calibration.phase_of`.
    names : list[str]
        Parameter columns to keep. From `figures.calibration.phase_of`.
    good_cost_share : float
        Share of the best cost within which a trial is good, when the phase found no interval.

    Returns
    -------
    pd.DataFrame
        The parameters with `trial`, `cost`, `kept` and `good`.
    """
    out = table[names + ["trial", "cost"]].copy()
    out["kept"] = table["trial"].to_numpy() == (phase.get("best") or {}).get("trial")
    out["good"] = good_mask(table, widths_of(phase), good_cost_share)
    return out


# -- units of the parameters -------------------------------------------------------------------


def _option_of(session: Session, name: str) -> str:
    """The key of the project a parameter writes, `model.K` for K.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.
    name : str
        Name of a parameter of the search.

    Returns
    -------
    str
        Key of the project it writes, `model.<name>` when the session names none.
    """
    keys = session.document.get("keys") or {}
    return str(keys.get(name, f"model.{name}"))


def _unit_of(session: Session, name: str) -> str:
    """The unit of a parameter in SI spelling, when the option it writes knows it.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.
    name : str
        Name of a parameter of the search.

    Returns
    -------
    str
        Unit of the parameter, empty when unknown.
    """
    row = BOUNDS.get(_option_of(session, name).rsplit(".", 1)[-1])
    return str(row[3]) if row else ""


def option_unit(column: str) -> str:
    """The unit of a column of a result table named after a `model.` option, SI spelling.

    Parameters
    ----------
    column : str
        Name of a column of a result table.

    Returns
    -------
    str
        Unit of the option, empty when the column is no known `model.` option.
    """
    if not column.startswith("model."):
        return ""
    row = BOUNDS.get(column.rsplit(".", 1)[-1])
    return str(row[3]) if row else ""


def axis_label(session: Session, name: str) -> str:
    """A parameter on an axis, with its unit when the option it writes knows it.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.
    name : str
        Name of a parameter of the search.

    Returns
    -------
    str
        Name followed by its unit in brackets.
    """
    unit = written_unit(_unit_of(session, name))
    return f"{name} ({unit})" if unit else name


def column_label(column: str) -> str:
    """A column of a result table on an axis, with its unit when it is a `model.` option.

    Parameters
    ----------
    column : str
        Name of a column of a result table.

    Returns
    -------
    str
        Name followed by its unit in brackets when known.
    """
    unit = written_unit(option_unit(column))
    return f"{column} ({unit})" if unit else column


def _is_conductivity(session: Session, name: str) -> bool:
    """Whether a parameter is a conductivity in m/s: the only one a ratio with the recharge is.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.
    name : str
        Name of a parameter of the search. Set in `figures.calibration.root_search_table`.

    Returns
    -------
    bool
        True for a conductivity in m/s.
    """
    option = _option_of(session, name).rsplit(".", 1)[-1]
    return option in CONDUCTIVITY_IDS and _unit_of(session, name) == "m/s"


# -- the project of the session ----------------------------------------------------------------


def _config_of(session: Session) -> dict:
    """The `config.toml` of the project the session ran, {} when it is not there.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.

    Returns
    -------
    dict
        Content of `config.toml`, empty when the file is absent.
    """
    file = session.path / "config.toml"
    if not file.is_file():
        return {}
    return tomllib.loads(file.read_text(encoding="utf-8"))


def _targets_config_of(session: Session) -> dict:
    """The `[calibration.targets]` of the project, by target name.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.

    Returns
    -------
    dict
        The `[calibration.targets]` table, by target name.
    """
    return (_config_of(session).get("calibration") or {}).get("targets") or {}


def _periods_of(session: Session) -> dict[str, tuple]:
    """The calibration and check period of each target, from the project the session ran.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.

    Returns
    -------
    dict[str, tuple]
        (`period`, `check_period`) of each target, by name.
    """
    return {
        name: (target.get("period"), target.get("check_period"))
        for name, target in _targets_config_of(session).items()
        if isinstance(target, dict)
    }


def _target_names(row: dict) -> list[str]:
    """The names of the targets of a phase, read whatever nesting the session wrote them in.

    Parameters
    ----------
    row : dict
        Row of the phase, from `figures.calibration.phase_of`.

    Returns
    -------
    list[str]
        Names of the targets of the phase.
    """
    names = []
    for key, sizes in (row.get("targets") or {}).items():
        names += list(sizes) if isinstance(sizes, dict) else [key]
    return names


def _series_targets_of(session: Session, row: dict) -> dict[str, str]:
    """The variable each series target of a phase observes, by target name, from its `observed`.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.
    row : dict
        Row of the phase, from `figures.calibration.phase_of`.

    Returns
    -------
    dict[str, str]
        Variable observed by each series target, by target name.
    """
    out = {}
    for name in _target_names(row):
        target = _targets_config_of(session).get(name)
        if not isinstance(target, dict):
            continue
        variable = target.get("variable")
        observed = target.get("observed")
        if variable is None and isinstance(observed, str) and observed[5:] in OBSERVED:
            variable = OBSERVED[observed[5:]]
        if variable is None:
            continue  # a network or balance target gives no series
        shown(str(variable))  # refuses an unknown variable, naming the known ones
        out[name] = str(variable)
    return out


def _gap_unit(session: Session, row: dict) -> str:
    """The unit of the signed gap: metres only when one target of the phase gives it in metres.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.
    row : dict
        Row of the phase, from `figures.calibration.phase_of`.

    Returns
    -------
    str
        "m" or an empty string.
    """
    names = _target_names(row)
    if len(names) != 1:
        return ""  # several signed targets: the gap is divided by their accuracies
    target = _targets_config_of(session).get(names[0]) or {}
    metric = target.get("metric")
    observed = str(target.get("observed", ""))
    if metric == "distance_gap" or (metric is None and observed.endswith("hydrography")):
        return "m"
    return ""


# -- the tables --------------------------------------------------------------------------------


def calibration_progress_table(session: Session, site: str | None = None) -> pd.DataFrame:
    """Give the cost of each scored trial and the best cost so far.

    One row per trial that gave a score, with its phase, its number and whether it is the kept one.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.
    site : str | None, optional
        Site to keep, None for all the trials.

    Returns
    -------
    pd.DataFrame
        Columns phase, trial, cost, best, kept.

    Raises
    ------
    DisplayError
        When no trial was played or none gave a score.
    """
    table = session.trials()
    if table.empty:
        raise DisplayError(f"{session.name} played no trial, there is nothing to draw", code="E700")
    kept_of = {row["name"]: (row.get("best") or {}).get("trial") for row in phases_of(session)}
    rows = []
    for name in dict.fromkeys(table["phase"]):
        one = _scored(session, name, site)
        if one.empty:
            continue
        rows.append(
            one[["phase", "trial", "cost"]].assign(
                best=np.minimum.accumulate(one["cost"].to_numpy(float)),
                kept=one["trial"].to_numpy() == kept_of.get(name),
            )
        )
    if not rows:
        raise DisplayError(
            f"{session.name} played no trial that gave a score, there is nothing to draw",
            code="E700",
        )
    return pd.concat(rows, ignore_index=True)


def calibration_landscape_table(
    session: Session, phase: Phase = None, site: Site = None, *, good_cost_share: GoodShare = 0.1
) -> pd.DataFrame:
    """Give the trials of a phase that searched two parameters or more.

    One column per parameter, in SI, with `trial`, `cost`, `kept` and `good`.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.
    phase : Phase, optional
        Name of a phase of the session, None for the last one.
    site : Site, optional
        Site of a phase that searched one site at a time.
    good_cost_share : GoodShare, optional
        Share of the best cost within which a trial is good, when the phase found no interval.

    Returns
    -------
    pd.DataFrame
        One row per trial, with the bounds in `attrs["bounds"]`.

    Raises
    ------
    DisplayError
        When the phase searched fewer than two parameters, or `figures.calibration.trials_of`
        refuses it.
    """
    row = phase_of(session, phase, site)
    names = list(row["parameters"])
    if len(names) < 2:
        raise DisplayError(
            f"the phase {row['name']} searched one parameter, there is no pair to draw", code="E700"
        )
    out = _with(trials_of(session, row["name"], site), row, names, good_cost_share)
    out.attrs["bounds"] = bounds_of(row)
    return out


def _bracket_of(x: np.ndarray, gap: np.ndarray) -> tuple[float, float] | None:
    """The closing bracket: the closest pair of trials on both sides of the zero, in `x`.

    Parameters
    ----------
    x : np.ndarray
        Searched value or ratio of each trial. Set in `figures.calibration.root_search_table`.
    gap : np.ndarray
        Signed gap of each trial, in the order of `x`. Set in
        `figures.calibration.root_search_table`.

    Returns
    -------
    tuple[float, float] | None
        Two values of `x` around the last sign change of the gap, or None without one.
    """
    order = np.argsort(x)
    walked, signs = x[order], gap[order]
    crossings = np.nonzero(signs[:-1] * signs[1:] < 0)[0]
    if not crossings.size:
        return None
    last = int(crossings[-1])
    return (float(walked[last]), float(walked[last + 1]))


def root_search_table(session: Session, phase: Phase = None, site: Site = None) -> pd.DataFrame:
    """Give the trials of a root search and its closing bracket.

    Each row holds the searched value (SI), the signed gap, the value over the mean recharge and
    whether the trial is kept. The closing bracket is in the attrs, in the value and in the ratio,
    so that the figure brings it to the quantity it draws. The two distances of the network are
    columns when the session keeps them.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.
    phase : Phase, optional
        Name of a phase of the session, None for the last one that holds a signed gap.
    site : Site, optional
        Site of a phase that searched one site at a time.

    Returns
    -------
    pd.DataFrame
        One row per trial with a signed gap, the brackets and the labels in `attrs`.

    Raises
    ------
    DisplayError
        When no trial holds a signed gap or the phase searched several parameters.
    """
    if phase is None:
        trials = session.trials()
        phase = next(iter(trials.loc[trials["signed"].notna(), "phase"].iloc[::-1]), None)
    row = phase_of(session, phase, site)
    one = trials_of(session, row["name"], site)
    one = one[one["signed"].notna()]
    if one.empty:
        raise DisplayError(
            f"no trial of the phase {row['name']} holds a signed gap, no root search", code="E700"
        )
    names = list(row["parameters"])
    if len(names) != 1:
        raise DisplayError(
            f"a root search runs on one parameter, the phase {row['name']} searched "
            + ", ".join(names),
            code="E700",
        )
    (name,) = names
    value = one[name].to_numpy(float)
    gap = one["signed"].to_numpy(float)
    recharge = next((c for c in one.columns if c.endswith("mean_recharge")), None)
    ratio = (
        value / one[recharge].to_numpy(float) if recharge is not None else np.full(len(one), np.nan)
    )
    out = pd.DataFrame(
        {
            "trial": one["trial"].to_numpy(),
            "value": value,
            "signed": gap,
            "ratio": ratio,
            "kept": one["trial"].to_numpy() == (row.get("best") or {}).get("trial"),
        }
    )
    for tail, column in (("D_so", "d_so"), ("D_os", "d_os")):
        found = next((c for c in one.columns if c.endswith("." + tail)), None)
        out[column] = one[found].to_numpy(float) if found is not None else np.nan
    out.attrs["parameter"] = name
    out.attrs["bounds"] = bounds_of(row)[name]
    out.attrs["conductivity"] = _is_conductivity(session, name)
    out.attrs["gap_unit"] = _gap_unit(session, row)
    out.attrs["title"] = phase_title(row, session)
    out.attrs["bracket"] = _bracket_of(value, gap)
    out.attrs["bracket_ratio"] = _bracket_of(ratio, gap) if np.isfinite(ratio).any() else None
    return out


def parameter_costs_table(
    session: Session, phase: Phase = None, site: Site = None, *, good_cost_share: GoodShare = 0.1
) -> pd.DataFrame:
    """Give the trials of a phase with one column per searched parameter.

    Parameters are in SI, with `trial`, `cost`, `kept` and `good`.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.
    phase : Phase, optional
        Name of a phase of the session, None for the last one. From `figures.calibration.phase_of`.
    site : Site, optional
        Site of a phase that searched one site at a time.
    good_cost_share : GoodShare, optional
        Share of the best cost within which a trial is good, when the phase found no interval.

    Returns
    -------
    pd.DataFrame
        One row per trial, with `attrs["bounds"]` and `attrs["widths"]`.
    """
    row = phase_of(session, phase, site)
    names = list(row["parameters"])
    out = _with(trials_of(session, row["name"], site), row, names, good_cost_share)
    out.attrs["bounds"], out.attrs["widths"] = bounds_of(row), widths_of(row)
    return out


def parameter_values_table(
    session: Session, phase: Phase = None, site: Site = None, *, good_cost_share: GoodShare = 0.1
) -> pd.DataFrame:
    """The values the histograms draw, one column per parameter, SI.

    The sample of a Bayesian method when the phase kept one, else the good trials of the phase.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.
    phase : Phase, optional
        Name of a phase of the session, None for the last one. From `figures.calibration.phase_of`.
    site : Site, optional
        Site of a phase that searched one site at a time.
    good_cost_share : GoodShare, optional
        Share of the best cost within which a trial is good, when the phase found no interval.

    Returns
    -------
    pd.DataFrame
        One column per parameter, with `trial` when the rows are the good trials.
    """
    row = phase_of(session, phase, site)
    names = list(row["parameters"])
    sample = row.get("sample")
    if sample:
        return pd.DataFrame([{name: float(one[name]) for name in names} for one in sample])
    table = trials_of(session, row["name"], site)
    good = good_mask(table, widths_of(row), good_cost_share)
    return table.loc[good, names + ["trial"]].reset_index(drop=True)


def fitted_series_table(
    session: Session,
    *,
    phase: Phase = None,
    site: Site = None,
    good_cost_share: GoodShare = 0.1,
) -> pd.DataFrame:
    """Give the measured series of a phase against the kept and good trials.

    The columns are target, station, variable, start and end of each step (the end is the stamp of
    the series), observed, kept (the simulated values of the kept trial), low and high (the envelope
    of the good trials), all in SI. The calibration and check periods of each target are in the
    attrs.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.
    phase : Phase, optional
        Name of a phase of the session, None for the last one.
    site : Site, optional
        Site of a phase that searched one site at a time.
    good_cost_share : GoodShare, optional
        Share of the best cost within which a trial is good, when the phase found no interval.

    Returns
    -------
    pd.DataFrame
        One row per target, station and step, with the periods, the title and the legend text in
        `attrs`.

    Raises
    ------
    DisplayError
        When the phase scores no series, or the kept trial has none that can be drawn.
    """
    row = phase_of(session, phase, site)
    name = row["name"]
    variables = _series_targets_of(session, row)
    if not variables:
        targets = ", ".join(_target_names(row)) or "none"
        raise DisplayError(
            f"the phase {name} scores only {targets}, which are no series of the model, no fitted "
            "series to draw: name a phase that scores a series",
            code="E700",
        )
    kept = (row.get("best") or {}).get("trial")
    table = trials_of(session, name, site)
    good = table.loc[good_mask(table, widths_of(row), good_cost_share), "trial"].tolist()
    frames = {}
    for trial in sorted({kept, *good} - {None}):
        try:
            frames[trial] = session.series(trial, phase=name, site=site)
        except NotFoundError:
            if trial == kept:
                raise DisplayError(
                    f"the kept trial {kept} of {name} has no series of {', '.join(variables)}",
                    code="E700",
                ) from None

    def aligned(trial: int) -> pd.DataFrame:
        """Give the series of one trial in a fixed row order.

        Parameters
        ----------
        trial : int
            Number of the trial. Set in `figures.calibration.fitted_series_table`.

        Returns
        -------
        pd.DataFrame
            Rows of the series targets, sorted by target, station and time.
        """
        frame = frames[trial]
        frame = frame[frame["target"].isin(variables)]
        return frame.sort_values(["target", "station", "time"]).reset_index(drop=True)

    kept_frame = aligned(kept)
    if kept_frame.empty:
        raise DisplayError(
            f"no trial of {name} holds a series of {', '.join(variables)}", code="E700"
        )
    if kept_frame["time"].isna().any():
        raise DisplayError(
            f"the series of the phase {name} hold undated values, they cannot be drawn on a time axis",
            code="E700",
        )
    out = kept_frame[["target", "station", "time"]].copy()
    out["variable"] = [variables[str(one)] for one in out["target"]]
    out["observed"] = kept_frame["observed"].to_numpy()
    out["kept"] = kept_frame["simulated"].to_numpy()
    stacked = pd.concat([aligned(trial)["simulated"] for trial in frames], axis=1)
    out["low"], out["high"] = stacked.min(axis=1).to_numpy(), stacked.max(axis=1).to_numpy()
    out = out.sort_values(["target", "station", "time"]).reset_index(drop=True)
    starts = np.empty(len(out), dtype="datetime64[ns]")
    for index in out.groupby(["target", "station"]).indices.values():
        time = out["time"].to_numpy()[index]
        delta = np.median(np.diff(time)) if time.size > 1 else np.timedelta64(30, "D")
        starts[index[1:]] = time[:-1]
        starts[index[0]] = time[0] - delta
    out = out.rename(columns={"time": "end"})
    out.insert(3, "start", starts)
    out = out[["target", "station", "variable", "start", "end", "observed", "kept", "low", "high"]]
    out.attrs["periods"] = _periods_of(session)
    out.attrs["title"] = phase_title(row, session)
    out.attrs["good"] = good_label(widths_of(row), good_cost_share)
    return out


# -- the figures ------------------------------------------------------------------------------


def _star(ax, x, y) -> None:
    """The kept trial as a star.

    Parameters
    ----------
    ax : Axes
        Axes to draw on.
    x : float
        Position of the kept trial along x.
    y : float
        Position of the kept trial along y.
    """
    style = theme.style_of(ax)
    ax.scatter([x], [y], marker="*", s=90, color=style.colours.best, linewidths=0, label="kept", zorder=5, clip_on=False)  # fmt: skip


def _found_text(row: dict) -> str:
    """The values found in a phase, each with the interval of its width, on one line.

    Parameters
    ----------
    row : dict
        Row of the phase, from the session document. Set in
        `figures.calibration.calibration_progress`.

    Returns
    -------
    str
        Kept value of each parameter with its interval, on one line.
    """
    widths = widths_of(row)
    lines = []
    for name, value in (row.get("best") or {}).get("values", {}).items():
        width = widths.get(name)
        if _usable_one(width):
            low = float(width["low"]) if width.get("low") is not None else -math.inf
            high = float(width["high"]) if width.get("high") is not None else math.inf
            lines.append(f"{name} = {value:.4g} [{low:.3g}, {high:.3g}]")
        else:
            lines.append(f"{name} = {value:.4g}")
    return "   ".join(lines)


def calibration_progress(
    session: Session,
    *,
    site: Site = None,
    width: theme.Width = "double",
    style: theme.Look = theme.Style(),
) -> Figure:
    """The cost of each trial in order, the best so far and the trial kept, one panel per phase.

    The panels do not share a cost axis: two phases do not share a unit. The title of a panel gives
    the phase and, when it did not end, its status; the values found sit on its right, never over
    the points.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.
    site : Site, optional
        Site to keep, None for all the trials.
    width : theme.Width, optional
        Width on the page, "single", "medium" or "double".
    style : theme.Look, optional
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    Figure
        The matplotlib figure.
    """
    table = calibration_progress_table(session, site)
    rows = {row["name"]: row for row in phases_of(session)}
    names = list(dict.fromkeys(table["phase"]))
    fig, axes = theme.new_figure(width, 0.7, 1, len(names), style=style)
    for ax, name in zip(axes[0], names, strict=True):
        one = table[table["phase"] == name]
        cost = one["cost"].to_numpy(float)
        ax.scatter(one["trial"], cost, s=9, color=style.colours.trial, linewidths=0, label="trial", zorder=3, clip_on=False)  # fmt: skip
        ax.step(one["trial"], one["best"], where="post", color=style.colours.simulated, linewidth=style.data_line_width, label="best so far", zorder=4)  # fmt: skip
        kept = one[one["kept"]]
        if len(kept):
            _star(ax, kept["trial"].iloc[0], kept["cost"].iloc[0])
        if cost.min() > 0 and cost.max() / cost.min() > style.log_span:
            ax.set_yscale("log")
        ax.xaxis.set_major_locator(MaxNLocator(integer=True))
        theme.dress(ax, "Trial", "Cost")
        row = rows.get(name, {"name": name, "status": session.status})
        theme.title(ax, left=phase_title(row, session), right=_found_text(row))
        theme.legend(ax)
    theme.letter(axes[0])
    return signed(fig, session)


def calibration_landscape(
    session: Session,
    *,
    phase: Phase = None,
    site: Site = None,
    good_cost_share: GoodShare = 0.1,
    width: theme.Width = "double",
    style: theme.Look = theme.Style(),
) -> Figure:
    """The cost over each pair of parameters of a phase.

    The axes are the ones of the search, between its bounds. The kept trial is a star and the good
    trials are ringed.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.
    phase : Phase, optional
        Name of a phase of the session, None for the last one.
    site : Site, optional
        Site of a phase that searched one site at a time.
    good_cost_share : GoodShare, optional
        Share of the best cost within which a trial is good, when the phase found no interval.
    width : theme.Width, optional
        Width on the page, "single", "medium" or "double".
    style : theme.Look, optional
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    Figure
        The matplotlib figure.
    """
    table = calibration_landscape_table(session, phase, site, good_cost_share=good_cost_share)
    row = phase_of(session, phase, site)
    names = [c for c in table.columns if c not in ("trial", "cost", "kept", "good")]
    count = len(names) - 1
    bounds = table.attrs["bounds"]
    costs = table["cost"].to_numpy(float)
    low, high = float(costs.min()), float(costs.max())
    if low == high:
        low, high = (low / 2, high * 2) if low > 0 else (low - 0.5, high + 0.5)
    # a log colour scale needs strictly positive costs: a zero or negative cost is linear
    norm = LogNorm(low, high) if low > 0 and high / low > style.log_span else Normalize(low, high)
    fig, axes = theme.new_figure(width, 0.8, count, count, style=style)
    points = None
    for i in range(1, len(names)):
        for j in range(i, count):
            axes[i - 1, j].set_visible(False)
        for j in range(i):
            ax, x, y = axes[i - 1, j], names[j], names[i]
            points = ax.scatter(table[x], table[y], c=costs, cmap=colour_map("viridis"), norm=norm, s=12, linewidths=0, zorder=3, clip_on=False)  # fmt: skip
            good = table["good"].to_numpy(dtype=bool)
            ax.scatter(table.loc[good, x], table.loc[good, y], s=60, facecolors="none", edgecolors=style.colours.best, linewidths=0.8, label=good_label(widths_of(row), good_cost_share), zorder=4)  # fmt: skip
            kept = table["kept"].to_numpy(dtype=bool)
            if kept.any():
                _star(ax, table.loc[kept, x].iloc[0], table.loc[kept, y].iloc[0])
            for setter, one in ((ax.set_xscale, x), (ax.set_yscale, y)):
                if bounds[one][2] == "log":
                    setter("log")
            ax.set_xlim(bounds[x][0], bounds[x][1])
            ax.set_ylim(bounds[y][0], bounds[y][1])
            theme.dress(ax, axis_label(session, x), axis_label(session, y))
            theme.title(ax, left=phase_title(row, session))
    shown_axes = [ax for ax in axes.flat if ax.get_visible()]
    bar = fig.colorbar(points, ax=shown_axes, fraction=0.05, pad=0.02, aspect=30)
    bar.set_label("Cost", fontsize=style.text_size)
    bar.ax.tick_params(labelsize=style.small_text_size)
    theme.legend(shown_axes[0])
    return signed(fig, session)


def root_search(
    session: Session,
    *,
    phase: Phase = None,
    site: Site = None,
    against: Against = "ratio",
    width: theme.Width = "single",
    style: theme.Look = theme.Style(),
) -> Figure:
    """The signed gap between the simulated and the mapped network against the searched parameter.

    The parameter is drawn over the mean recharge, or as it is with `against = "value"`.
    Without `phase`, the last phase that searched a root is drawn.

    The axis is log when the parameter is searched in log, the ratio included, and the bracket is
    brought to the quantity drawn. The ratio is drawn only for a conductivity in m/s. The two
    distances of the network go in a second panel when the session keeps them.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.
    phase : Phase, optional
        Name of a phase of the session, None for the last one that holds a signed gap.
    site : Site, optional
        Site of a phase that searched one site at a time.
    against : Against, optional
        x axis, the searched "value" or its "ratio" over the mean recharge of each trial.
    width : theme.Width, optional
        Width on the page, "single", "medium" or "double".
    style : theme.Look, optional
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    Figure
        The matplotlib figure.
    """
    table = root_search_table(session, phase, site)
    name = table.attrs["parameter"]
    low, high, scale = table.attrs["bounds"]
    use_ratio = (
        against == "ratio" and table.attrs["conductivity"] and bool(table["ratio"].notna().any())
    )
    x = table["ratio"] if use_ratio else table["value"]
    bracket = table.attrs["bracket_ratio"] if use_ratio else table.attrs["bracket"]
    with_distances = bool(table["d_so"].notna().any() and table["d_os"].notna().any())
    # two panels do not fit a column of 85 mm
    wide = "double" if with_distances and width == "single" else width
    fig, axes = theme.new_figure(wide, 0.9, 1, 2 if with_distances else 1, style=style)
    ax = axes[0, 0]
    order = np.argsort(x.to_numpy(float))
    walked, gaps = x.to_numpy(float)[order], table["signed"].to_numpy(float)[order]
    ax.plot(walked, gaps, "o-", color=style.colours.simulated, markersize=3, label="signed gap", zorder=3)  # fmt: skip
    ax.axhline(0.0, color=style.colours.ink, linewidth=style.line_width, zorder=2)
    if bracket is not None:
        ax.axvspan(bracket[0], bracket[1], color=style.colours.band, alpha=0.6, linewidth=0, label="closing bracket", zorder=1)  # fmt: skip
    kept = table["kept"].to_numpy(dtype=bool)
    if kept.any():
        ax.axvline(x[kept].iloc[0], color=style.colours.best, linestyle="--", linewidth=style.data_line_width, label="kept value", zorder=2)  # fmt: skip
    if scale == "log":
        ax.set_xscale("log")
    if use_ratio:
        pad = 10.0**0.1
        ax.set_xlim(float(walked.min()) / pad, float(walked.max()) * pad)
    else:
        ax.set_xlim(low, high)
    xlabel = f"{name} / mean recharge" if use_ratio else axis_label(session, name)
    theme.dress(ax, xlabel, "Signed gap (m)" if table.attrs["gap_unit"] else "Signed gap")
    theme.title(ax, left=table.attrs["title"])
    theme.legend(ax, loc="lower left")  # the gap runs from the top left down to the right
    if with_distances:
        second = axes[0, 1]
        for column, label, colour in (
            ("d_so", "simulated to observed", style.colours.simulated),
            ("d_os", "observed to simulated", style.colours.best),
        ):
            second.plot(walked, table[column].to_numpy(float)[order], "o-", color=colour, markersize=3, label=label)  # fmt: skip
        second.set_xscale(ax.get_xscale())
        second.set_xlim(ax.get_xlim())
        theme.dress(second, xlabel, "Distance (m)")
        theme.title(second, left="Distance between the networks")
        theme.legend(second)
    return signed(fig, session)


def parameter_costs(
    session: Session,
    *,
    phase: Phase = None,
    site: Site = None,
    width: theme.Width = "double",
    style: theme.Look = theme.Style(),
) -> Figure:
    """The cost against each parameter of the phase, one panel each, with the interval found shaded.

    A trial that holds no value of the parameter is left out and counted in the title of the panel.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.
    phase : Phase, optional
        Name of a phase of the session, None for the last one.
    site : Site, optional
        Site of a phase that searched one site at a time.
    width : theme.Width, optional
        Width on the page, "single", "medium" or "double".
    style : theme.Look, optional
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    Figure
        The matplotlib figure.
    """
    row = phase_of(session, phase, site)
    table = parameter_costs_table(session, row["name"], site)
    names = [c for c in table.columns if c not in ("trial", "cost", "kept", "good")]
    bounds, widths = table.attrs["bounds"], table.attrs["widths"]
    fig, axes = theme.new_figure(width, 0.7, 1, len(names), style=style)
    for k, (ax, name) in enumerate(zip(axes[0], names, strict=True)):
        one = table.dropna(subset=[name])
        missing = len(table) - len(one)
        ax.scatter(one[name], one["cost"], s=9, color=style.colours.trial, linewidths=0, label="trial", zorder=3, clip_on=False)  # fmt: skip
        found = widths.get(name)
        if _usable_one(found):
            lo = float(found["low"]) if found.get("low") is not None else bounds[name][0]
            hi = float(found["high"]) if found.get("high") is not None else bounds[name][1]
            ax.axvspan(lo, hi, color=style.colours.band, alpha=0.6, linewidth=0, label="interval found", zorder=1)  # fmt: skip
        kept = table[table["kept"]]
        if len(kept) and np.isfinite(kept[name].iloc[0]):
            _star(ax, kept[name].iloc[0], kept["cost"].iloc[0])
        if bounds[name][2] == "log":
            ax.set_xscale("log")
        if one["cost"].min() > 0 and one["cost"].max() / one["cost"].min() > style.log_span:
            ax.set_yscale("log")
        ax.set_xlim(bounds[name][0], bounds[name][1])
        theme.dress(ax, axis_label(session, name), "Cost")
        right = (
            f"{missing} of {len(table)} trials hold no {name}"
            if missing
            else f"{len(table)} trials"
        )
        theme.title(ax, left=phase_title(row, session) if k == 0 else "", right=right)
        theme.legend(ax)
    theme.letter(axes[0])
    return signed(fig, session)


def parameter_values(
    session: Session,
    *,
    phase: Phase = None,
    site: Site = None,
    bins: Annotated[int, "bins of the histograms, over the whole range of the search"] = 12,
    few_trials: Annotated[
        int, "below this many values, one tick per value is drawn and no histogram", expert(ge=1)
    ] = 10,
    good_cost_share: GoodShare = 0.1,
    width: theme.Width = "double",
    style: theme.Look = theme.Style(),
) -> Figure:
    """One histogram per parameter: the sample a Bayesian method gave, else the good trials.

    The bins cover the whole range of the search, so that one value fills one bin; below `few_trials`
    values, one tick is drawn per value and no histogram. The bounds of the search are the limits of
    the axis.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.
    phase : Phase, optional
        Name of a phase of the session, None for the last one.
    site : Site, optional
        Site of a phase that searched one site at a time.
    bins : int, optional
        Number of bins of the histograms, over the whole range of the search.
    few_trials : int, optional
        Number of values below which one tick per value replaces the histogram.
    good_cost_share : GoodShare, optional
        Share of the best cost within which a trial is good, when the phase found no interval.
    width : theme.Width, optional
        Width on the page, "single", "medium" or "double".
    style : theme.Look, optional
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    Figure
        The matplotlib figure.

    Raises
    ------
    DisplayError
        When `bins` is below 1.
    """
    if bins < 1:
        raise DisplayError(f"bins takes one bin at least, got {bins}", code="E700")
    row = phase_of(session, phase, site)
    table = parameter_values_table(session, row["name"], site, good_cost_share=good_cost_share)
    names = list(row["parameters"])
    bounds, every = bounds_of(row), trials_of(session, row["name"], site)
    label = (
        "sample" if row.get("sample") is not None else good_label(widths_of(row), good_cost_share)
    )
    fig, axes = theme.new_figure(width, 0.7, 1, len(names), style=style)
    for k, (ax, name) in enumerate(zip(axes[0], names, strict=True)):
        low, high, scale = bounds[name]
        edges = (
            np.logspace(np.log10(low), np.log10(high), bins + 1)
            if scale == "log"
            else np.linspace(low, high, bins + 1)
        )
        drawn = []
        for values, colour, text in (
            (
                pd.to_numeric(every[name], errors="coerce").dropna().to_numpy(float),
                style.colours.trial,
                "every trial",
            ),
            (
                pd.to_numeric(table[name], errors="coerce").dropna().to_numpy(float),
                style.colours.simulated,
                label,
            ),
        ):
            if not values.size:
                continue
            drawn.append(values.size)
            if values.size >= few_trials:
                ax.hist(values, bins=edges, weights=np.full(values.size, 100.0 / values.size), color=colour, alpha=0.6 if text == "every trial" else 1.0, label=text)  # fmt: skip
            else:
                ax.plot(values, np.zeros(values.size), linestyle="none", marker="|", markersize=12, color=colour, label=text, clip_on=False)  # fmt: skip
        if scale == "log":
            ax.set_xscale("log")
        ax.set_xlim(low, high)
        share = any(size >= few_trials for size in drawn)
        if not share:
            ax.set_yticks([])
            ax.set_ylim(-0.5, 1.0)  # a rug of ticks, at the bottom of the panel
        theme.dress(ax, axis_label(session, name), "Share (%)" if share else "")
        right = f"{drawn[-1]} {'draws' if label == 'sample' else label}" if drawn else ""
        theme.title(ax, left=phase_title(row, session) if k == 0 else "", right=right)
        theme.legend(ax)
    theme.letter(axes[0])
    return signed(fig, session)


def fitted_series(
    session: Session,
    *,
    phase: Phase = None,
    site: Site = None,
    good_cost_share: GoodShare = 0.1,
    width: theme.Width = "double",
    style: theme.Look = theme.Style(),
) -> Figure:
    """The measured series of a phase, the kept trial and the band of the good trials.

    The series are drawn as steps over their period, and the calibration and check periods are
    shaded up to their last day, a period the series hold no value of is not shaded.

    Parameters
    ----------
    session : Session
        Calibration session, from `calibration.journal.open_session`.
    phase : Phase, optional
        Name of a phase of the session, None for the last one.
    site : Site, optional
        Site of a phase that searched one site at a time.
    good_cost_share : GoodShare, optional
        Share of the best cost within which a trial is good, when the phase found no interval.
    width : theme.Width, optional
        Width on the page, "single", "medium" or "double".
    style : theme.Look, optional
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    Figure
        The matplotlib figure.
    """
    table = fitted_series_table(session, phase=phase, site=site, good_cost_share=good_cost_share)
    periods = table.attrs["periods"]
    groups = list(dict.fromkeys(zip(table["target"], table["station"], strict=True)))
    fig, axes = theme.new_figure(width, 0.45, len(groups), style=style)
    for k, (ax, (target, station)) in enumerate(zip(axes[:, 0], groups, strict=True)):
        one = table[(table["target"] == target) & (table["station"] == station)].copy()
        how = shown(str(one["variable"].iloc[0]))
        one[["observed", "kept", "low", "high"]] *= how.factor  # SI to the unit of the label
        edges = np.append(one["start"].to_numpy(), one["end"].to_numpy()[-1])
        low = np.append(one["low"].to_numpy(), one["low"].to_numpy()[-1])
        high = np.append(one["high"].to_numpy(), one["high"].to_numpy()[-1])
        ax.fill_between(edges, low, high, step="post", color=style.colours.band, linewidth=0, label=table.attrs["good"], zorder=2)  # fmt: skip
        steps(ax, one, one["kept"], style.colours.simulated, label="kept trial", zorder=3)  # fmt: skip
        ax.plot(middle_of(one), one["observed"], ".", color=style.colours.observed, markersize=4, label="measured", zorder=4)  # fmt: skip
        period, check = periods.get(str(target), (None, None))
        for dates, colour, label in (
            (period, style.colours.unsaturated, "calibration period"),
            (check, style.colours.band, "check period"),
        ):
            if not dates:
                continue
            first = pd.Timestamp(dates[0])
            # both days of the period are included, so the shading stops at the day after its end
            last = pd.Timestamp(dates[1]) + pd.Timedelta(1, "D")
            if ((one["start"] >= first) & (one["end"] <= last)).any():
                ax.axvspan(first, last, color=colour, alpha=0.35, linewidth=0, label=label, zorder=1)  # fmt: skip
        theme.dress(ax, ylabel=how.title)
        theme.title(ax, left=table.attrs["title"] if k == 0 else "", right=str(station))
        theme.legend(ax)
    theme.letter(axes[:, 0])
    return signed(fig, session)


def signed(fig: Figure, session: Session) -> Figure:
    """The figure with a line under it: the session, its state and the version of HydroModPy.

    Parameters
    ----------
    fig : Figure
        Figure to sign. From `figures.theme.new_figure`.
    session : Session
        Calibration session, from `calibration.journal.open_session`.

    Returns
    -------
    Figure
        The same figure.
    """
    text = f"{session.name} · HydroModPy {version('hydromodpy')} · {session.status}"
    style = theme.style_of(fig)
    fig.supxlabel(text, fontsize=style.tiny_size, color=style.colours.muted)
    return fig


FIGURES = {
    "calibration_progress": calibration_progress,
    "calibration_landscape": calibration_landscape,
    "root_search": root_search,
    "parameter_costs": parameter_costs,
    "parameter_values": parameter_values,
    "fitted_series": fitted_series,
}
"""The figures of this family."""
