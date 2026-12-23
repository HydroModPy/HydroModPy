---
run: starter
---

# Profile a run

Every run records the time of its steps, so you can see where the time of a slow run goes before
you change anything.

```bash
hmp show demo profile          # one row per step
hmp figure demo profile        # the same as horizontal bars
hmp run project.toml --profile --force   # print the table when the run ends
```

The steps are the site, the data, the mesh, the model, the build of the solver files, the solve
and the record of the results. `total_s` is the time of the step, `count` how many times it ran
and `share` its part of the step that holds it.

For the time inside MODFLOW 6, set {toml}`solver.profile`. The timing tree of its listing is then
added under `solve`:

```bash
hmp run project.toml --set solver.profile=true --force
```

## From Python

A run keeps its table. To time your own calls, give a {class}`hydromodpy.Call` with a
{class}`hydromodpy.Clock`:

```python
import hydromodpy as hmp

project = hmp.config.load("project.toml")
call = hmp.Call.local(project.root, clock=hmp.Clock())
run = hmp.run(project, call, force=True)
print(run.profile()[["path", "total_s", "share"]])
```

The times of a clock add up over its calls, so make one for each measurement.
