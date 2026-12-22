"""The state a run left, for another run to start from.

`final_state.zarr` of a sealed run holds the last head, the lake stages with the lake ids and the
concentration of each solute, in float64. A run being read may have none (it was written by hand, or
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
    """The completed run a name, an id or a folder leads to. A folder is read from `root`."""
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
    """The last head (nlay, n) in m, NaN on inactive cells, and the stage of each lake, m."""
    import zarr

    final = run.path / "final_state.zarr"
    if final.is_dir():
        group = zarr.open_group(str(final), mode="r")
        head = mask_sentinels(np.asarray(group["head"][:], dtype=np.float64))
        stages = {}
        if "lake_stage" in group:
            values = np.asarray(group["lake_stage"][:], dtype=np.float64).reshape(-1)
            stages = dict(zip(map(str, group["lake"][:]), map(float, values), strict=True))
    else:
        head = np.asarray(run.field("head").isel(time=-1).values, dtype=np.float64)
        stages = {}
    if final.is_dir() and not set(lake_ids) <= set(stages):
        raise ConfigError(
            f"{run.name} ended with the lakes {sorted(stages) or 'none'} and this run has "
            f"{sorted(lake_ids)}: start from a run that holds these lakes",
            code="E102",
        )
    return PriorState(
        np.atleast_2d(head),
        {name: stages[name] for name in lake_ids if name in stages},
        path=str(run.path),
        run_id=run.run_id,
    )
