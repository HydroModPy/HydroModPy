"""Play a project: the file says what is done, for the command line and for a script alike.

    done = hmp.run(hmp.config.load("project.toml"))      # what `hmp run project.toml` plays

`[run] mode` names the work, and a `[sites]` table repeats it on each of its rows. What comes back
depends on it:

| `[run] mode` | one catchment | with `[sites]` |
|---|---|---|
| `simulation`, `prepare` | a `Run` | the table of the cases |
| `calibration` | a `Session` | one `Session` for all the sites |
| `spinup` | a `SpinupResult` | refused |

Each line of the table has its own function, `pipeline.run`, `pipeline.calibrate`, `pipeline.spinup`
and `campaign.run_project`. A script that wants more control calls them.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from hydromodpy.call import Call
from hydromodpy.config.schema import ProjectBase
from hydromodpy.errors import UsageError
from hydromodpy.model import Model
from hydromodpy.solvers import StepView

if TYPE_CHECKING:
    import geopandas as gpd

    from hydromodpy.calibration.journal import Session
    from hydromodpy.pipeline.spinup import SpinupResult
    from hydromodpy.runs.run import Run


def refuse_many_sites(project: ProjectBase) -> None:
    """Refuse `[sites]` in a mode that plays one catchment.

    Parameters
    ----------
    project : ProjectBase
        Project to play or to check.

    Raises
    ------
    UsageError
        When the project has `[sites]` and its mode is `spinup`.
    """
    if project.sites is not None and project.mode == "spinup":
        raise UsageError(
            f'[run] mode = "{project.mode}" plays one catchment, take [sites] out of the project',
            code="E001",
        )


def run(
    project: ProjectBase,
    call: Call | None = None,
    *,
    model: Model | None = None,
    force: bool = False,
    resume: bool = False,
    on_step: Callable[[StepView], None] | None = None,
    forcing: Callable | None = None,
    draw: bool = True,
    show: bool = False,
) -> Run | Session | SpinupResult | gpd.GeoDataFrame:
    """Play a project as its `[run] mode` and its `[sites]` say.

    Parameters
    ----------
    project : ProjectBase
        Project to play.
    call : Call | None, optional
        Bounds of the work, completed by the project.
    model : Model | None, optional
        Model of the project changed by a script: what differs is kept in the run. One run only.
    force : bool, optional
        Compute again even when the same solution is there. A calibration starts a new session.
    resume : bool, optional
        Open the last failed or stopped run of this name again, in the same folder. A calibration
        and a table of sites go on without it.
    on_step : Callable[[StepView], None] | None, optional
        Function that sees each step of the flow as it ends. One run only.
    forcing : Callable | None, optional
        Function that sets the recharge, the wells or the lake runoff at the start of each step
        (`solvers/forcing.py`). What it set is kept in the run. One run only.
    draw : bool, optional
        False leaves the figures of the project to the caller. One run only.
    show : bool, optional
        Draw the steps on the terminal as `hmp run` does.

    Returns
    -------
    Run | Session | SpinupResult | geopandas.GeoDataFrame
        The run, the session of a calibration, the cycles of a spin-up, or the table of the cases
        of `[sites]`. A session or a case that did not end well says it in its `status`.

    Raises
    ------
    UsageError
        When an argument does not go with what the project plays.
    """
    mode, many = project.mode, project.sites is not None
    refuse_many_sites(project)
    what = "[sites]" if many and mode != "calibration" else f'mode = "{mode}"'
    if what == "[sites]" or mode in ("calibration", "spinup"):
        alone = {"model": model, "on_step": on_step, "forcing": forcing}
        given = [name for name, value in alone.items() if value is not None]
        given += [] if draw else ["draw"]
        given += ["resume"] if resume and mode == "spinup" else []
        given += ["force"] if force and mode != "calibration" else []
        if given:
            raise UsageError(
                f"{', '.join(given)} is for one run, and the project plays {what}: leave it out"
                + (", or trash the runs to play again" if "force" in given else ""),
                code="E001",
            )
    call = project.call(call, show=show)
    if mode == "calibration":
        from hydromodpy.campaign.calibrate import site_projects
        from hydromodpy.pipeline.calibrate import calibrate

        sites = site_projects(project, call) if many else None
        return calibrate(project, call, sites=sites, force=force)
    if many:
        from hydromodpy.campaign.run import run_project

        return run_project(project, call)
    if mode == "spinup":
        from hydromodpy.pipeline.spinup import spinup

        return spinup(project, call)
    from hydromodpy.pipeline.run import run as one_run

    return one_run(
        project,
        call,
        model=model,
        force=force,
        resume=resume,
        on_step=on_step,
        forcing=forcing,
        draw=draw,
    )
