"""README.md of a run: what each file holds, and how to read it without HydroModPy."""

from __future__ import annotations

from pathlib import Path

from hydromodpy.fields import FIELDS
from hydromodpy.io import atomic_write_text
from hydromodpy.runs.zarr_store import Study

FILES = {
    "config.toml": "the project that was run, every option with the file it comes from",
    "provenance.json": "the versions, the digest and the licence of each input, the solver binaries",
    "outcome.json": "the state of the run, its error when it failed",
    "manifest.json": "the seal: the size and the SHA-256 of each file and of each Zarr array",
    "edits.zarr": "the arrays of the model a script changed before the run",
    "applied_forcing.npz": "the rates a function set during the run",
    "fields.zarr": "the fields on the mesh, with the mesh itself (UGRID 1.0, CF 1.11)",
    "final_state.zarr": "the last state in full precision, to start another run",
    "tables": "budgets, series and parameters, one Parquet file each",
    "profile.parquet": "the time each step took",
    "solver": "the files of the solver",
}
"""What may be in a run folder, in the order a reader opens it."""

READING = """## Reading it

The fields open with xarray, and with xugrid to draw or cut the mesh:

```python
import xarray as xr

fields = xr.open_zarr("fields.zarr", consolidated=False)
fields["head"].isel(time=-1, layer=0)
```

The tables open with pandas, DuckDB or any reader of Parquet:

```python
import pandas as pd

pd.read_parquet("tables/budgets.parquet")
```

The catchment and the river networks are GeoParquet, which QGIS opens.
In QGIS a mesh field is a layer once exported: `hmp export <run> head --format netcdf`.
"""


def write_readme(folder: Path, name: str, study: Study) -> Path:
    """Write the README of a run from what is in its folder.

    Parameters
    ----------
    folder : Path
        Run folder whose content is listed. From `RunFolder.path`.
    name : str
        Name of the run. From `RunFolder.name`.
    study : Study
        Description of the study.

    Returns
    -------
    Path
        Path of the `README.md` written.
    """
    lines = [f"# {study.title or name}", ""]
    if study.objective:
        lines += [study.objective, ""]
    said = {
        "Run": name if study.title else None,
        "Site": study.site,
        "Site described in": study.reference,
        "Authors": ", ".join(study.creators) or None,
        "Contact": study.contact,
        "Licence": study.license,
        "DOI": study.doi,
        "Acknowledgement": study.attribution,
    }
    lines += [f"- {key}: {value}" for key, value in said.items() if value]
    lines += ["", "## What is here", ""]
    lines += [f"- `{file}`: {says}." for file, says in FILES.items() if (folder / file).exists()]
    lines += ["", READING, "## Fields", ""]
    lines += ["| name | unit | what it is |", "|---|---|---|"]
    for field, about in FIELDS.items():
        if (folder / "fields.zarr" / field).is_dir():
            lines.append(f"| `{field}` | {about.units} | {about.long_name} |")
    lines += ["", "All quantities are in SI units. NaN means not computed, 0 is a zero.", ""]
    return atomic_write_text(folder / "README.md", "\n".join(lines))
