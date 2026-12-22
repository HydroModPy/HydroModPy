# Quick start

Install HydroModPy, write a first project, run it in a few seconds, then read what the run
wrote. After the two lines that install it, everything below runs offline on a synthetic
catchment.

```bash
pip install hydromodpy
hmp install-binaries          # the MODFLOW 6.8.2 executables, once
mkdir demo && cd demo
hmp init .                    # writes a starter project.toml
hmp run project.toml          # solves it and writes runs/demo/
hmp status                    # the runs of the project
hmp show demo                 # what the run is
hmp show demo water_table_depth
```

`hmp init` writes a starter {toml}`run.name` = `demo`: a synthetic 1 km square of 10 by 10
cells, a 30 m aquifer drained at the ground, one steady month then a year of monthly
recharge, solved by MODFLOW 6. {doc}`first-model` walks through the file, the run folder and
a ten-line Python script that does the same without a TOML file.

`hmp run project.toml` prints one line per fact of the run: its folder, its id, its status,
its label, when it started and ended. The run is sealed when it ends: `manifest.json` holds
one digest per file, and the files it names do not change after that.

Run it again unchanged and nothing is computed: the run already there is given back. Change
one key, with an edit or with `--set model.K=2e-4`, and the run is written beside it as
`demo_v2`.

## Then

- {doc}`install` for conda, Windows, Docker and what to do when something fails.
- {doc}`concepts` for the words the rest of this guide uses: project, site, run, session.
- {doc}`example-04` for a real catchment, the Nançon, month by month from 2000 to 2002.
- {doc}`../reference/parameters/index` for one key: `hmp explain model.K` answers in a terminal.
- {doc}`from-v2` or {doc}`from-v1` if you have projects written for an earlier version.

```{toctree}
:maxdepth: 1
:hidden:

install
first-model
concepts
example-04
calibrate-k
many-catchments
share-a-simulation
cluster
from-v2
from-v1
```
