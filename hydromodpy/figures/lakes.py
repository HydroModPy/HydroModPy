"""The abacus and the water budget of a lake of a run.

    fig = hmp.figures.lake_abacus(run)               # the largest lake when the run has several
    fig = hmp.figures.lake_budget(run, lake="lac0")

`lake_abacus` draws the volume and the area of one lake against its stage, as the abacus given in
the project draws them. The abacus is read through the reader of `data/lakes.py`, from the inputs of
the provenance of the run: every file, by its `lake_id` column or the `lake_id` of its source, else
the file stem, in CSV or in parquet. The range of stages the run reached on this abacus is shaded,
and the crest of the first outlet of the lake is drawn when the configuration of the run keeps it.

`lake_budget` draws the stage, the volume and each flow of the lake along time, stacked, with their
closure.

The signs are the ones the solver writes in the table `timeseries` at the station `lake:<id>`
(`LEAVES_THE_LAKE` in `solvers/modflow6/results.py`): `rainfall`, `runoff`, `inflow`, `outlet_inflow`,
`from_mover`, `aquifer_to_lake`, `evaporation` and `withdrawal` are positive when water enters the
lake, `outlet_outflow` and `to_mover` are positive when water leaves it, and `lake_storage` is
negative while the lake fills. The budget of the lake over one period is

    rain + runoff + inflow + outlet_inflow + from_mover + aquifer_to_lake + evaporation
    + withdrawal - outlet_outflow = dV/dt = -lake_storage

so the residual of the left side against `-lake_storage` is what the table and the title of
`lake_budget` give. `lake_bed_vertical_exchange` is a part of `aquifer_to_lake` (the connections
under the dam), it is not counted again.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import numpy as np
import pandas as pd
from matplotlib.colors import to_hex
from matplotlib.figure import Figure

from hydromodpy.call import Call
from hydromodpy.data.lakes import LakeAbacusFile, read_abacus
from hydromodpy.data.source import Request
from hydromodpy.errors import DisplayError, NotFoundError
from hydromodpy.runs.run import Run
from hydromodpy.units import as_length

from . import theme
from .budget import stack_steps, term_colours
from .quantities import colour_map, shown
from .timeseries import days_axis, on_axis, steps, time_bounds_of

FLOWS = (
    "rainfall",
    "runoff",
    "inflow",
    "outlet_inflow",
    "from_mover",
    "aquifer_to_lake",
    "evaporation",
    "withdrawal",
    "outlet_outflow",
)
"""The flows of a lake in stacking order, as the solver writes them in the table `timeseries` at
the station `lake:<id>`."""

LEAVES = frozenset({"outlet_outflow", "to_mover"})
"""The flows written positive when the water leaves the lake, the sign `LEAVES_THE_LAKE` gives them."""

Lake = Annotated[str | None, "the id of the lake, the largest of the run when unset"]
VOLUME_SCALE, AREA_SCALE = 1.0e6, 1.0e6  # m3 to hm3 and m2 to km2, the units of the abacus figure


# -- the numbers: the tables -------------------------------------------------------------------


def lake_ids_of(run: Run) -> list[str]:
    """The ids of the lakes of the run, the stations of its `stage` series.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.

    Returns
    -------
    list[str]
        Sorted ids of the lakes.

    Raises
    ------
    DisplayError
        When the run kept no lake stage.
    """
    if "timeseries" not in run.tables():
        raise DisplayError(f"{run.name} kept no timeseries, it solved no lake", code="E700")
    frame = run.table("timeseries")
    stages = frame.loc[frame["variable"] == "stage", "station_id"].astype(str)
    ids = sorted({s.removeprefix("lake:") for s in stages if s.startswith("lake:")})
    if not ids:
        raise DisplayError(f"{run.name} kept no lake stage in its timeseries", code="E700")
    return ids


def _chosen(run: Run, lake: str | None) -> str:
    """Choose the lake to draw.

    It is `lake`, else the one whose project abacus holds the most water at full pool.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    lake : str | None
        Id of the lake, None for the largest of the run.

    Returns
    -------
    str
        Id of the lake to draw.

    Raises
    ------
    DisplayError
        When the run solved no such lake.
    """
    ids = lake_ids_of(run)
    if lake is not None:
        if lake not in ids:
            raise DisplayError(
                f"{run.name} solved no lake {lake!r}, it has {', '.join(ids)}", code="E700"
            )
        return lake
    if len(ids) == 1:
        return ids[0]
    full = {name: float(_project_abacus(run, name)["volume"].iloc[-1]) for name in ids}
    return max(full, key=lambda name: full[name])


def _abacus_sources(run: Run) -> list[tuple[str, str | None]]:
    """The lake abacus inputs of the provenance as (path, `lake_id` of its source in the config).

    The provenance keeps the resolved path of every input; the config keeps the `lake_id` written
    beside the path of each source, matched here by the end of the path.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.

    Returns
    -------
    list[tuple[str, str | None]]
        (path, `lake_id` of its source in the configuration) of each abacus input.
    """
    inputs = [
        item
        for item in run.provenance().get("inputs", [])
        if "lake_abacus" in str(item.get("source", ""))
    ]
    written = run.config().get("data", {}).get("lake_abacus", {}).get("sources", [])
    sources = []
    for item in inputs:
        path = str(item["path"])
        lake_id = None
        for source in written:
            given = str(source.get("path", "")).removeprefix("data:")
            if given and path.endswith(given):
                lake_id = source.get("lake_id")
                break
        sources.append((path, lake_id))
    return sources


def _project_abacus(run: Run, lake: str) -> pd.DataFrame:
    """Read the abacus of one lake from the inputs of the run.

    Every input file is read by `data.lakes.read_abacus`, in CSV or parquet. A row belongs to a lake
    by the `lake_id` column or the `lake_id` of its source, else the file stem.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    lake : str
        Id of the lake. From `figures.lakes._chosen` or set in `figures.lakes._chosen`.

    Returns
    -------
    pd.DataFrame
        Columns `stage`, `volume` and `sarea`, sorted by stage.

    Raises
    ------
    DisplayError
        When the run read no abacus, a file is missing or no row is for this lake.
    """
    sources = _abacus_sources(run)
    if not sources:
        raise DisplayError(
            f"{run.name} read no lake abacus, declare [data] lake_abacus in the project",
            code="E700",
        )
    call = Call.local(run.path)
    request = Request(variable="lake_abacus", folder=call.data_root / "lake_abacus")
    frames = []
    for path, lake_id in sources:
        try:
            loaded = read_abacus(LakeAbacusFile(path=Path(path), lake_id=lake_id), request, call)
        except NotFoundError:
            raise DisplayError(
                f"the lake abacus {path} of {run.name} is not on disk anymore, restore it or rerun "
                "the project",
                code="E700",
            ) from None
        frames.append(loaded.features)
    frame = pd.concat(frames, ignore_index=True)
    frame["lake_id"] = frame["lake_id"].astype(str)
    rows = frame[frame["lake_id"] == lake]
    if rows.empty and len(lake_ids_of(run)) == 1 and frame["lake_id"].nunique() == 1:
        rows = frame  # one abacus file for the one lake of the run
    if rows.empty:
        raise DisplayError(
            f"the lake abacus inputs of {run.name} hold no row for lake {lake!r}, they hold "
            f"{', '.join(sorted(frame['lake_id'].unique()))}",
            code="E700",
        )
    return rows[["stage", "volume", "sarea"]].sort_values("stage").reset_index(drop=True)


def _weir_of(run: Run, lake: str) -> float | None:
    """The crest of the first outlet of the lake in the configuration of the run, None when unset.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    lake : str
        Id of the lake. From `figures.lakes._chosen`.

    Returns
    -------
    float | None
        Crest elevation in m, or None.
    """
    try:
        return as_length(run.config()["model"]["lakes"][lake]["outlets"][0]["crest"])
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def lake_abacus_table(run: Run, *, lake: Lake = None) -> pd.DataFrame:
    """The stage, volume and area of one lake, as the abacus of the project gives them.

    Columns: `stage` (m), `volume` (m3) and `sarea` (m2). The attrs hold `lake`, the `stage_range`
    the run reached on this abacus and the `weir` crest.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    lake : Lake, optional
        Id of the lake, None for the largest of the run.

    Returns
    -------
    pd.DataFrame
        Columns `stage` (m), `volume` (m3), `sarea` (m2), with `lake`, `stage_range` and `weir` in
        `attrs`.
    """
    name = _chosen(run, lake)
    table = _project_abacus(run, name)
    stage = run.series("stage", f"lake:{name}")
    table.attrs["lake"] = name
    table.attrs["stage_range"] = (float(stage.min()), float(stage.max()))
    table.attrs["weir"] = _weir_of(run, name)
    return table


def lake_budget_table(run: Run, *, lake: Lake = None) -> pd.DataFrame:
    """The stage, the volume and each flow of one lake along time, in SI, with their closure.

    One row per period and flow: `start` and `end` on the axis of the figure, `stage` (m) and
    `volume` (m3) repeated on the rows of their period, `term`, `flux` (m3/s, the sign the solver
    writes: positive enters the lake, except `outlet_outflow` which leaves it), `closure`, the sum
    of the flows of the period with the signs of the budget above, and `residual`, that closure
    against the storage change `-lake_storage`.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    lake : Lake, optional
        Id of the lake, None for the largest of the run.

    Returns
    -------
    pd.DataFrame
        One row per period and flow, fluxes in m3/s, with `closure` and `residual`.

    Raises
    ------
    DisplayError
        When the run kept no flow of the lake.
    """
    name = _chosen(run, lake)
    starts, ends, dated = time_bounds_of(run)
    axis_start, axis_end = on_axis(starts, ends, dated)
    frame = run.table("timeseries")
    held = frame[frame["station_id"].astype(str) == f"lake:{name}"].pivot_table(
        index="timestep", columns="variable", values="value", aggfunc="first"
    )
    held = held.reindex(range(len(starts)))
    terms = [term for term in FLOWS if term in held.columns]
    if not terms:
        raise DisplayError(
            f"{run.name} kept no flow of lake {name!r} in its timeseries, it has "
            f"{', '.join(sorted(set(held.columns) - {'stage', 'lake_volume'})) or 'none'}",
            code="E700",
        )
    signs = np.array([-1.0 if term in LEAVES else 1.0 for term in terms])
    closure = held[terms].to_numpy(float) @ signs
    storage = (
        held["lake_storage"].to_numpy(float)
        if "lake_storage" in held
        else np.full(len(starts), np.nan)
    )
    stage = held["stage"].to_numpy(float) if "stage" in held else np.full(len(starts), np.nan)
    volume = (
        held["lake_volume"].to_numpy(float)
        if "lake_volume" in held
        else np.full(len(starts), np.nan)
    )
    table = pd.concat(
        [
            pd.DataFrame(
                {
                    "start": axis_start,
                    "end": axis_end,
                    "stage": stage,
                    "volume": volume,
                    "term": term,
                    "flux": held[term].to_numpy(float),
                    "closure": closure,
                    "residual": closure + storage,
                }
            )
            for term in terms
        ],
        ignore_index=True,
    )
    table.attrs["lake"] = name
    table.attrs["dated"] = dated
    return table


def _flow_colours(terms: list[str], style: theme.Style) -> dict[str, str]:
    """Give one colour to each flow of a lake.

    The colours are the ones of `figures.budget.term_colours` while the palette has enough entries,
    else one hue of a ramp per flow, since a lake can stack more flows than the palette has colours.

    Parameters
    ----------
    terms : list[str]
        Names of the flows, in stacking order. Set in `figures.lakes.lake_budget`.
    style : theme.Style
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    dict[str, str]
        Colour of each flow, by name.
    """
    if len(terms) <= len(style.series_colours):
        return term_colours(terms, style)
    ramp = colour_map("turbo")
    return {term: to_hex(ramp(rank / (len(terms) - 1))) for rank, term in enumerate(terms)}


# -- the figures ------------------------------------------------------------------------------


def lake_abacus(
    run: Run,
    *,
    lake: Lake = None,
    width: theme.Width = "medium",
    style: theme.Look = theme.Style(),
) -> Figure:
    """The volume and the area of the lake against its stage, as the abacus of the project gives them.

    Volume on the bottom axis in hm3, area on the top axis in km2, both against the stage in m. The
    band shades the stages the run reached on this abacus, and the dashed line is the crest of the
    first outlet when the configuration keeps one. The note gives the lake and its full pool.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    lake : Lake, optional
        Id of the lake, None for the largest of the run.
    width : theme.Width, optional
        Width on the page, "single", "medium" or "double".
    style : theme.Look, optional
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    Figure
        The matplotlib figure.
    """
    table = lake_abacus_table(run, lake=lake)
    name = table.attrs["lake"]
    stage = table["stage"].to_numpy(float)
    fig, axes = theme.new_figure(width, 0.9, style=style)
    ax = axes[0, 0]
    top = ax.twiny()
    ax.plot(
        table["volume"].to_numpy(float) / VOLUME_SCALE,
        stage,
        color=style.colours.lake,
        label="volume, project abacus",
    )
    top.plot(
        table["sarea"].to_numpy(float) / AREA_SCALE,
        stage,
        ls=":",
        color=style.colours.water_table,
        label="area, project abacus",
    )
    ax.set_xlim(left=0)
    top.set_xlim(left=0)
    low, high = table.attrs["stage_range"]
    if low < high:  # one level reached: no band to shade
        ax.axhspan(low, high, color=style.colours.band, alpha=0.35, zorder=0)
    weir = table.attrs["weir"]
    if weir is not None:
        ax.axhline(weir, ls="--", color=style.colours.outlet, label="weir crest")
    theme.dress(ax, xlabel="Volume (hm$^3$)", ylabel=shown("stage").title, grid=True)
    theme.dress(top, xlabel="Area (km$^2$)", grid=False)
    top.spines["top"].set_visible(True)
    top.xaxis.set_label_position("top")
    theme.title(ax, left="Abacus of the lake", right=f"lake {name}")
    ax.set_title(ax.get_title(loc="left"), loc="left", fontsize=style.title_size, pad=18)
    reached = f"{low:.2f}" if f"{low:.2f}" == f"{high:.2f}" else f"{low:.2f} to {high:.2f}"
    # the abacus rises with the stage, so the upper left corner holds no curve
    theme.note(
        ax,
        f"Lake {name}\nrun: {reached} m\n"
        f"full pool {table['volume'].iloc[-1] / VOLUME_SCALE:.3g} hm$^3$",
        x=0.02,
        y=0.98,
    )
    handles, names = ax.get_legend_handles_labels()
    more, extra = top.get_legend_handles_labels()
    ax.legend(
        handles + more,
        names + extra,
        fontsize=style.small_text_size,
        framealpha=0.8,
        edgecolor="none",
        loc="center left",
        bbox_to_anchor=(1.02, 0.5),
    )
    return theme.signed(fig, run)


def lake_budget(
    run: Run,
    *,
    lake: Lake = None,
    width: theme.Width = "double",
    style: theme.Look = theme.Style(),
) -> Figure:
    """The stage, the volume and the flows of the lake along time, each on its own panel.

    The stage and the volume are steps of the periods on their own panels, so one never sits under
    the other. The bottom panel stacks each flow of the lake, above zero what enters it and below
    what leaves it, one colour per flow, and draws their sum, which the storage of the
    lake must balance. A flow that is always zero is left out. The title of the bottom panel gives the worst residual of
    that closure against the storage change.

    Parameters
    ----------
    run : Run
        Run folder, read on demand.
    lake : Lake, optional
        Id of the lake, None for the largest of the run.
    width : theme.Width, optional
        Width on the page, "single", "medium" or "double".
    style : theme.Look, optional
        Look shared by every figure, the keys of `[figures.style]`.

    Returns
    -------
    Figure
        The matplotlib figure.
    """
    table = lake_budget_table(run, lake=lake)
    name = table.attrs["lake"]
    terms = list(dict.fromkeys(table["term"]))
    one = table[table["term"] == terms[0]]
    has_volume = bool(one["volume"].notna().any())
    fig, axes = theme.new_figure(width, 0.30, 2 + int(has_volume), sharex=True, style=style)
    stage_ax, flows = axes[0, 0], axes[-1, 0]
    volume_ax = axes[1, 0] if has_volume else None
    steps(stage_ax, one, one["stage"], style.colours.water_table, label="stage")
    theme.dress(stage_ax, ylabel=shown("stage").title)
    theme.title(stage_ax, left="Stage of the lake", right=f"lake {name}")
    if volume_ax is not None:
        steps(volume_ax, one, one["volume"] / VOLUME_SCALE, style.colours.lake, label="volume")
        theme.dress(volume_ax, ylabel="Volume (hm$^3$)")
        theme.title(volume_ax, left="Volume of the lake")
    signed = table["flux"].where(~table["term"].isin(LEAVES), -table["flux"])
    worked = [term for term in terms if (table.loc[table["term"] == term, "flux"].abs() > 0).any()]
    if worked:
        stack_steps(flows, table.assign(flux=signed), worked, 1.0, _flow_colours(worked, style))
    steps(flows, one, one["closure"], style.colours.ink, label="sum of the flows")
    theme.dress(flows, ylabel=f"Lake flows ({shown('rainfall').unit})")
    worst = float(np.nanmax(np.abs(one["residual"]))) if np.isfinite(one["residual"]).any() else 0.0
    theme.title(
        flows,
        left="Flows of the lake",
        right=f"max |residual| {worst:.3g} {shown('rainfall').unit}",
    )
    if not table.attrs["dated"]:
        days_axis(flows)
    theme.legend(flows, ncols=3, loc="upper center", bbox_to_anchor=(0.5, -0.12))
    theme.letter(list(axes[:, 0]))
    return theme.signed(fig, run)


FIGURES = {"lake_abacus": lake_abacus, "lake_budget": lake_budget}
"""The figures of this family."""
