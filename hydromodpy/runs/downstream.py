"""What the water released by the aquifer carries down the streams, on the pixels of the DEM.

    loads = run.downstream("nitrate", time="2002-10-15")
    loads["concentration"].plot()

The release of each mesh cell is spread on the pixels it covers and routed down the slopes of the
stored DEM (`terrain/mass.py`). Nothing is lost on the way, so a pixel holds what all the cells
above it release: the discharge, the mass flow of the solute, and their ratio.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import numpy as np
import xarray as xr

from hydromodpy.terrain import TERRAIN_ENGINES
from hydromodpy.terrain.mass import downstream_loads, stream_concentration

from .run import Run


def downstream(
    run: Run, solute: str | None = None, *, time: str | int = "last", engine: str = "numpy_d8"
) -> xr.Dataset:
    """The discharge (m3/s), and with a solute its mass flow (kg/s) and concentration (kg/m3).

    `time` is a date or the rank of a saved period, the last one when unset.

    Parameters
    ----------
    run : Run
        Run to read.
    solute : str | None, optional
        Name of the solute, None for the discharge alone.
    time : str | int, optional
        Date or rank of a saved period, the last one when unset.
    engine : str, optional
        Name of the terrain engine in `TERRAIN_ENGINES`.

    Returns
    -------
    xr.Dataset
        Fields on the pixels of the DEM with the coordinates `x` and `y`.
    """
    period = run.period(time)

    def at(name: str, of: str | None = None) -> np.ndarray:
        """Read a field of the run at the chosen period, with 0 in place of NaN.

        Parameters
        ----------
        name : str
            Name of the field.
        of : str | None, optional
            Solute of a concentration field, None for the others.

        Returns
        -------
        np.ndarray
            float64 values of the field.
        """
        chosen = run.field(name, of).isel(time=period)
        return np.nan_to_num(np.asarray(chosen.values, dtype=float))

    dem = run.raster("watershed_dem")
    water = at("groundwater_release")
    mass = at("seepage_mass_flow", solute).reshape(-1, water.size).sum(axis=0) if solute else water
    with tempfile.TemporaryDirectory() as work:
        discharge, load = downstream_loads(
            run.grid(), dem, TERRAIN_ENGINES[engine], water, mass, Path(work)
        )
    found = {"discharge": (discharge, "m3 s-1")}
    if solute:
        found["mass_flow"] = (load, "kg s-1")
        found["concentration"] = (stream_concentration(discharge, load), "kg m-3")
    a, _, c, _, e, f = dem.transform
    rows, cols = dem.shape
    return xr.Dataset(
        {k: (("y", "x"), r.values, {"units": unit}) for k, (r, unit) in found.items()},
        coords={"x": c + (np.arange(cols) + 0.5) * a, "y": f + (np.arange(rows) + 0.5) * e},
        attrs={"run": run.run_id, "solute": solute or ""},
    )
