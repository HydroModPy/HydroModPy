"""One parameter on several sites: a value per site, one value, one per class, or a line in a column.

    K = { bounds = [...], scale = "log" }                      a value per site
    K = { bounds = [...], scale = "log", across = "shared" }   one value for all of them
    K = { bounds = [...], scale = "log", classes = "geology" } one value per class of the column
    K = { bounds = [...], scale = "log", along = "slope" }     a straight line in the column

A line is searched by its two ends, the values on the site of least slope and on the one of most, so
both have the bounds of the parameter and need no scaling. Between them, with x the column,

    f(K) = f(K_low) + (f(K_high) - f(K_low)) (x - x_low) / (x_high - x_low)

where f is the scale of the search: for K in log, this is the regional law log10 K = a + b x.

A search has one unknown for each value it looks for. When every parameter has a value per site, each
site is a search of its own.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from hydromodpy.errors import ConfigError

from .options import ParameterOptions
from .parameters import Parameter, Space


@dataclass(frozen=True)
class Shared:
    """The unknowns of a search on several sites, and what each one is on a site.

    Parameters
    ----------
    space : Space
        Space of the unknowns of the search.
    rows : dict[str, dict[str, tuple[tuple[str, float], ...]]]
        Site -> parameter -> the unknowns it comes from, with their shares.
    along : dict[str, tuple[str, float, float]]
        Parameter -> its column, the least and the most value of the column.
    """

    space: Space
    # site -> parameter -> the unknowns it comes from, with their shares
    rows: dict[str, dict[str, tuple[tuple[str, float], ...]]]
    along: dict[str, tuple[str, float, float]]  # parameter -> its column, its least and its most

    def on(self, site: str, values: Mapping[str, float]) -> dict[str, float]:
        """The SI value of each parameter on a site, from the values of the unknowns.

        Parameters
        ----------
        site : str
            Name of the site.
        values : Mapping[str, float]
            Unknown name -> value in SI.

        Returns
        -------
        dict[str, float]
            Parameter name -> value on the site, SI.
        """
        out = {}
        for name, parts in self.rows[site].items():
            if len(parts) == 1:
                out[name] = values[parts[0][0]]
            else:
                parameter = self.space.parameters[parts[0][0]]
                position = sum(share * parameter.forward(values[u]) for u, share in parts)
                out[name] = parameter.back(position)
        return out

    def laws(self, values: Mapping[str, float]) -> list[str]:
        """The line each parameter follows in its column, as text: `log10 K = a + b slope`.

        Parameters
        ----------
        values : Mapping[str, float]
            Unknown name -> value in SI.

        Returns
        -------
        list[str]
            One equation per parameter that follows a line in a column.
        """
        out = []
        for name, (column, low, high) in self.along.items():
            ends = (f"{name}.{column}_low", f"{name}.{column}_high")
            parameter = self.space.parameters[ends[0]]
            first, last = (parameter.forward(values[end]) for end in ends)
            rate = (last - first) / (high - low)
            shown = f"log10 {name}" if parameter.scale == "log" else name
            out.append(f"{shown} = {first - rate * low:.4g} {rate:+.4g} {column}")
        return out


def is_shared(options: ParameterOptions) -> bool:
    """Whether sites share something of a parameter.

    Parameters
    ----------
    options : ParameterOptions
        Options of the parameter, from `[calibration.parameters]`.

    Returns
    -------
    bool
        True when `across` is shared or `classes` or `along` is set.
    """
    return options.across == "shared" or bool(options.classes or options.along)


def shared(
    options: Mapping[str, ParameterOptions],
    parameters: Mapping[str, Mapping[str, Parameter]],
    columns: Mapping[str, Mapping[str, Any]],
) -> Shared:
    """The unknowns of a search.

    `parameters` holds the parameters of each site with its bounds, `columns` the row of each site
    in the table.

    Parameters
    ----------
    options : Mapping[str, ParameterOptions]
        Parameter name -> its options, from `[calibration.parameters]`.
    parameters : Mapping[str, Mapping[str, Parameter]]
        Site -> parameter name -> its `Parameter` with its bounds.
    columns : Mapping[str, Mapping[str, Any]]
        Site -> its row in the sites table. Set in `pipeline.calibrate._unknowns`.

    Returns
    -------
    Shared
        The unknowns and how each site reads them.

    Raises
    ------
    ConfigError
        When the sites give different bounds or a column cannot be used.
    """
    sites = list(parameters)
    unknowns: dict[str, Parameter] = {}
    along: dict[str, tuple[str, float, float]] = {}
    rows: dict[str, dict] = {site: {} for site in sites}
    for name, option in options.items():
        on_sites = [parameters[site][name] for site in sites]
        if len(set(on_sites)) > 1:
            raise ConfigError(
                f"the sites share {name} and give it different bounds, write one pair", code="E101"
            )
        one = on_sites[0]
        if option.classes is not None:
            for site in sites:
                unknown = f"{name}.{_cell(columns, site, option.classes, name)}"
                unknowns[unknown] = one
                rows[site][name] = ((unknown, 1.0),)
        elif option.along is not None:
            x = {s: _number(columns, s, option.along, name) for s in sites}
            low, high = min(x.values()), max(x.values())
            if low == high:
                raise ConfigError(
                    f"{name} follows {option.along}, which is {low:g} on every site: a line needs "
                    'two values, use across = "shared"',
                    code="E101",
                )
            ends = (f"{name}.{option.along}_low", f"{name}.{option.along}_high")
            along[name] = (option.along, low, high)
            unknowns |= dict.fromkeys(ends, one)
            for site in sites:
                share = (x[site] - low) / (high - low)
                rows[site][name] = ((ends[0], 1.0 - share), (ends[1], share))
        else:
            unknowns[name] = one
            for site in sites:
                rows[site][name] = ((name, 1.0),)
    return Shared(Space(unknowns), rows, along)


def _cell(columns: Mapping[str, Mapping[str, Any]], site: str, column: str, name: str) -> Any:
    """Read the value of a column on a site.

    Parameters
    ----------
    columns : Mapping[str, Mapping[str, Any]]
        Site -> its row in the sites table. Set in `pipeline.calibrate._unknowns`.
    site : str
        Name of the site. Set in `calibration.sharing.shared`.
    column : str
        Name of the column. Set in `calibration.sharing.shared`.
    name : str
        Parameter that reads the column, for the refusal. Set in `calibration.sharing.shared`.

    Returns
    -------
    Any
        The value.

    Raises
    ------
    ConfigError
        When the site has no value in the column.
    """
    row = columns[site]
    if column not in row or row[column] is None or row[column] != row[column]:
        raise ConfigError(
            f"{name} reads the column {column}, which the site {site} does not have", code="E101"
        )
    return row[column]


def _number(columns: Mapping[str, Mapping[str, Any]], site: str, column: str, name: str) -> float:
    """Read the value of a column on a site as a number.

    Parameters
    ----------
    columns : Mapping[str, Mapping[str, Any]]
        Site -> its row in the sites table. Set in `pipeline.calibrate._unknowns`.
    site : str
        Name of the site. Set in `calibration.sharing.shared`.
    column : str
        Name of the column. Set in `calibration.sharing.shared`.
    name : str
        Parameter that reads the column, for the refusal. Set in `calibration.sharing.shared`.

    Returns
    -------
    float
        The value as a float.

    Raises
    ------
    ConfigError
        When the value is missing or is not a number.
    """
    value = _cell(columns, site, column, name)
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ConfigError(
            f"{name} follows {column} in a line, and the site {site} has {value!r} there: use "
            f'classes = "{column}"',
            code="E101",
        ) from None
