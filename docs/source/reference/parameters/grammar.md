# How a project file is written

A project file is TOML. Its sections are the ones of {doc}`index`, and a key nobody knows is
refused with the nearest one.

## Units

A bare number is in SI units, so metres, seconds, m/s and m3/s. A text carries its own unit, and
it is converted to SI. `m/day`, `m.day-1` and `m day-1` are the same unit, capitals and spaces do not
count, and an unknown unit is refused with the list of the ones the key takes.

```toml
[site]
crs = "EPSG:2154"
synthetic = { size = [1000, 1000], cells = [10, 10] }

[model]
thickness = "30 m"
K = "5 m/day"
drain = true
recharge = "0.8 mm/day"
```

A rain, recharge or evaporation key refuses a bare number other than 0. A month is a twelfth of a
year of 365.25 days.

## Dates

{toml}`run.start` and {toml}`run.end` are TOML dates, or date-times. The end is included, so
`end = 2001-12-31` holds the last day of 2001. {toml}`run.step` cuts the window in hours, days,
months or years, for instance `"1 month"`. A run without dates is one steady state.

## Short forms

Many tables take a bare value for their main key. `K = "5 m/day"` is
`K = { value = "5 m/day" }`, and {toml}`model.drain` takes `true`. Two ways of saying the same
thing in one table, for instance `value` and `map`, are refused.

## Layers of files

A file can sit on others. At its top, `base` names one or several files read before it, and
`unset` takes keys of those files away.

```text
base = "../common.toml"
unset = ["data.runoff"]

[model]
K = "2 m/day"
```

`hmp run project.toml --overlay other.toml` lays one more file on top, and
`--set model.K=2e-4` changes one key. The order is the base files, the file, the overlays, then
`--set`. Tables merge key by key. A table that picks another way replaces the one below it, so a
`map` removes a `value`. A list of tables with a `name` merges by name, and any other list is
replaced. A relative path is read from the folder of the file that writes it.

`hmp config project.toml` prints the project once its files are laid, with the origin of each key.
In a script, the same is `hmp.config.load(path, overlays=(...), set={...})`, and
`hmp.config.from_dict(tables, root=".")` takes the tables written in Python.

## Plugins

An installed package can add a name to a registry through an entry point of one of these groups:
`hydromodpy.solver`, `hydromodpy.data.source`, `hydromodpy.export.format`,
`hydromodpy.terrain.engine`, `hydromodpy.mesh.engine`, `hydromodpy.calibration.evaluator`,
`hydromodpy.calibration.optimizer` and `hydromodpy.figure`. The name is then written in a file
like a built-in one. A plugin cannot take a name that HydroModPy already has.
