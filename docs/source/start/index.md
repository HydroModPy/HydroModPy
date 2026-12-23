# Quick start

Install HydroModPy, write a first project, run it, then read what the run wrote. After the two
lines that install it, everything below runs offline in a few seconds, on a synthetic catchment.
For a catchment of yours, go to {doc}`my-catchment`.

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

{doc}`first-model` walks through the file, the run folder and a short Python script that does the
same without a TOML file.

## Then

- {doc}`my-catchment` for the outlet and the DEM of your own catchment.
- {doc}`install` for conda, Windows, Docker and what to do when something fails.
- {doc}`concepts` for the words the rest of the site uses: project, site, run, session.
- {doc}`example-04` for a real catchment, the Nançon, month by month from 2000 to 2002.
- {doc}`../reference/parameters/index` for one key: `hmp explain model.K` answers in a terminal.
- {doc}`../guides/move/index` if you have projects written for an earlier version.

```{toctree}
:maxdepth: 1
:hidden:

install
my-catchment
first-model
concepts
example-04
what-it-computes
```
