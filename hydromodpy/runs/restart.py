"""The state a run left, for another run to start from.

`final_state.zarr` of a sealed run holds the last head, the stage of each lake and of each stream
reach with their ids, and the concentration of each solute, in float64. A run being read may have none (it was written by hand, or
its store is all there is): its last stored head then serves, at the precision of the store.

The lakes are matched by id, never by rank, and a run whose lakes are not all there is refused.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from hydromodpy.errors import ConfigError, NotFoundError
from hydromodpy.model.initial import PriorState
from hydromodpy.runs.run import Run, named, open
from hydromodpy.store import mask_sentinels


def run_named(reference: str, root: Path, key: str = "[model.initial] run") -> Run:
    """The completed run a name, an id or a folder leads to. A folder is read from `root`.

    Parameters
    ----------
    reference : str
        Name, identifier or folder of a run.
    root : Path
        Folder of the project, from which a folder is read. From `Call.root`.
    key : str, optional
        Key of the project that holds the reference, quoted in the error.

    Returns
    -------
    Run
        Completed run it leads to.

    Raises
    ------
    ConfigError
        When it leads to no run.
    """
    folder = Path(root) / Path(reference).expanduser()
    try:
        return open(folder) if folder.is_dir() else named(root, reference)
    except NotFoundError as error:
        raise ConfigError(
            f"{key} = {reference!r} is no run of {Path(root) / 'runs'} and no run "
            "folder, give the name, the id or the folder of a completed run",
            code="E102",
        ) from error


def state_of(run: Run, lake_ids: list[str] | tuple[str, ...] = ()) -> PriorState:
    """The last head (nlay, n) in m, NaN on inactive cells, the stage of each lake and reach, m.

    Parameters
    ----------
    run : Run
        Run to start from.
    lake_ids : list[str] | tuple[str, ...], optional
        Identifiers of the lakes of the new run.

    Returns
    -------
    PriorState
        Last head (nlay, n) in m, NaN on inactive cells, with the stage of each lake and reach in m.

    Raises
    ------
    ConfigError
        When `final_state.zarr` lacks one of the lakes.
    """
    import zarr

    final = run.path / "final_state.zarr"
    if final.is_dir():
        group = zarr.open_group(str(final), mode="r")
        head = mask_sentinels(np.asarray(group["head"][:], dtype=np.float64))
        stages, reaches = _stages(group, "lake"), _stages(group, "reach")
    else:
        head = np.asarray(run.field("head").isel(time=-1).values, dtype=np.float64)
        stages, reaches = {}, {}
    if final.is_dir() and not set(lake_ids) <= set(stages):
        raise ConfigError(
            f"{run.name} ended with the lakes {sorted(stages) or 'none'} and this run has "
            f"{sorted(lake_ids)}: start from a run that holds these lakes",
            code="E102",
        )
    return PriorState(
        np.atleast_2d(head),
        {name: stages[name] for name in lake_ids if name in stages},
        reaches,
        path=str(run.path),
        run_id=run.run_id,
    )


def _stages(final, kind: str) -> dict[str, float]:
    """The stage of each lake or each reach of `final_state.zarr`, by id, m.

    Parameters
    ----------
    final : zarr.Group
        Zarr group of the final state. Set in `runs.restart.state_of`.
    kind : str
        "lake" or "reach".

    Returns
    -------
    dict[str, float]
        Stage in m by identifier, empty when the store holds none.
    """
    if f"{kind}_stage" not in final:
        return {}
    values = np.asarray(final[f"{kind}_stage"][:], dtype=np.float64).reshape(-1)
    return dict(zip(map(str, final[kind][:]), map(float, values), strict=True))
