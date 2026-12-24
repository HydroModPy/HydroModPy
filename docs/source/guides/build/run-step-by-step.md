---
run: starter
---

# Run step by step

A run plays a project in one go. `hmp.prepare` plays the steps before the solver and hands you
what each one made, so you can look at it, change the model and then solve. Use it when you want
to check a catchment or a mesh before a long solve, or to test a hypothesis that no key of the
file states.

## The steps

The steps are `site` (the terrain, the streams and the catchment), `data` (the records and the
maps), `mesh` (the ground and the cells) and `model` (what the solver reads). `until` stops after
one of them, and the default is `model`. Nothing is solved and no run folder is written.

This script runs in a folder made with `hmp init`:

```python
import hydromodpy as hmp

project = hmp.config.load("project.toml")
prepared = hmp.prepare(project, until="mesh")
print(prepared.grid.n_cells)

prepared = hmp.prepare(project)
model = prepared.model
print(model.grid.shape, model.K.shape, model.recharge.shape)
print(model.ground.min(), model.ground.max())
```

`prepared.site` holds the DEM and the catchment, `prepared.step` what the sources loaded,
`prepared.grid` the mesh and `prepared.model` the {class}`hydromodpy.Model`. From a terminal,
The mode `prepare` with {toml}`run.until` = `"mesh"` plays the same steps and keeps what they made in a run
folder, see {doc}`cut-a-catchment`.

## Change the model, then run it

The `Model` is a frozen dataclass in SI units with read-only arrays. You state a hypothesis with
`dataclasses.replace` and give the new model to `hmp.run`:

```python
import dataclasses

import hydromodpy as hmp

project = hmp.config.load("project.toml")
model = hmp.prepare(project).model
wetter = dataclasses.replace(model, recharge=1.2 * model.recharge)

base = hmp.run(project)
more = hmp.run(project, model=wetter)
print(more.name, more.series("discharge").mean() / base.series("discharge").mean())
```

The run writes what you changed in `edits.zarr`, and `provenance.json` says it came from a
script, so `hmp replay` can play it again. The second run takes the next version of the name.

A change that no array states, such as adding a well where there was none, is better written in
the project, with `--set` or an overlay file. Then the run can be replayed from the file alone.

## Draw a site before the solve

The mode `prepare` ({toml}`run.mode`) solves nothing. With {toml}`figures.report` = `true`, it writes one
page with the maps, the records and the stations of the site. {doc}`../calibrate/calibrate-k` and
{doc}`change-a-forcing-during-a-run` use the same `Model`.
