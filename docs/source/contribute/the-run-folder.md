---
run: example-04-run
---

# The run folder

A run is the folder `runs/<name>/`, then `runs/<name>_v2/` for the next run of the same name.
Everything a run knows is in it, in open formats, so another program can read it without
HydroModPy. {doc}`../reference/outputs` lists the fields and tables with their units.

## The files

`outcome.json` is the first file written and the last one rewritten. Its `status` is
`running`, then `completed`, `failed` or `stopped`, and its heartbeat says whether the
process is alive. `manifest.json` is the seal: it is written once the results are in place
and holds one digest per file and per Zarr array. A folder with a manifest is a completed run,
and nothing in it changes any more, except the notes, figures, exports, profile, report and
publication records.

`config.toml` is the project that was run, with the file or the `--set` each value came from.
`provenance.json` holds the versions, the digest and licence of each input, the solver binaries,
and under `options` the value of every option that moves a number, the defaults included. `fields.zarr` holds the fields on the mesh and the mesh itself, `final_state.zarr`
the last heads in double precision to start another run, and `tables/` one Parquet file per
table. A run whose Model was changed by a script also has `edits.zarr`.

## Read it without the library

The field store is one Zarr 3 group that follows CF 1.11 and UGRID 1.0, so xarray, xugrid and
QGIS open it. A table carries the units of its columns in the Arrow metadata of each field.

```python
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq
import xarray as xr

run = Path("runs/nancon_intermittence_mf6")
fields = xr.open_zarr(run / "fields.zarr", consolidated=False)
print(fields["head"].dims, fields.attrs["Conventions"])

schema = pq.read_schema(run / "tables" / "budgets.parquet")
print(schema.metadata[b"hmp.format"], schema.field("flux_in").metadata)
budgets = pd.read_parquet(run / "tables" / "budgets.parquet")
```

The dimensions of a time-varying field are `time`, `layer` and `face`. Times in the store are
seconds since 1970-01-01 UTC, at the end of each saved interval. In compact precision the
float fields are stored as float32 with 16 bits of mantissa.

## The format number

`FORMAT` in `hydromodpy/store.py` is the single number of the stored format, written in every
table footer and in the documents of the run. A newer format than the installed library knows
is refused. An older one is read, and the names and units it used are converted through
`hydromodpy/changes.toml`. When you change what a run stores, raise `FORMAT`, add the
conversion, and freeze a new run with `python -m tests.frozen.make --again` before the format
is published. `tests/frozen/README.md` explains the frozen files.

## The archive

`hmp publish` puts runs, calibrations and their data in an archive
({doc}`/guides/share/share-a-simulation`). Archives go in bases that nobody can write again, so their
layout has a number of its own, `VERSION` in `hydromodpy/runs/archive.py`. Its head lists what an
archive holds.

A key added to `archive.json` does not raise the number. A key that goes away or changes meaning
does, and `read_archive` then converts the older ones. Freeze an archive of the new layout with
`python -m tests.frozen.make`, and keep the ones of before: the tests read them all.

The modules that own the folder are `runs/folder.py` (claim, heartbeat, seal),
`runs/zarr_store.py` (fields and tables) and `runs/changes.py` (conversions). `runs/archive.py` reads an
archive and `pipeline/publish.py` writes it.
