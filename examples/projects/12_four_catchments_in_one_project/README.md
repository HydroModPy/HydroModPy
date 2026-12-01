# Example 12: four catchments in one project

Four catchments of Ille-et-Vilaine, the Nançon, the Flume, the Canut and the Néal, run in one
`[sites]` project from a table of their outlets. Every input comes from a public API: the
BD ALTI of the IGN for the DEM, BD Topage for the streams, Hub'Eau for the discharge, and the
SIM2 rain and ETP of Météo-France, which a soil reservoir turns into recharge day by day. Each
catchment is run with three versions of the model, so the project holds twelve cases, solved
monthly from 2015 to 2020 by MODFLOW 6. A run takes about nine minutes, downloads included.

## The files

- `catchments.csv`: one row per catchment, its name, label, Hub'Eau gauge and outlet.
- `model.toml`: the model the four catchments share, its data, three figures and two exports.
  It names no catchment, so it is not a run on its own.
- `project.toml`: the file to launch. It inherits `model.toml` and adds the `[sites]` table,
  the recipes, what `summary/` gathers, and one figure and one export.
- `low_sy.toml`: the recipe `low_sy`, which inherits `project.toml`, lowers Sy and adds a figure.
- `py1_plan_and_launch.py`: reads the table, resolves the plan, opens one case in a `hmp.Lab`
  to look at its data before any solve, launches the cases and writes `summary/`.
- `py2_explore_the_results.py`: reads the runs back, scores them again, draws figures of
  HydroModPy and one of its own.

## How a `[sites]` project works

A `[sites]` project crosses a table of catchments with a set of recipes. Each pair is a case
named `<site>-<recipe>`, run in its own process. Here 4 catchments and 3 recipes give 12 cases.

The table has free columns. `[sites.bind]` says which key of the configuration each column
fills, so the row of the Flume writes `site.gauge = "J721401001"` and the outlet into every
case of the Flume. The data sources name no station: the Hub'Eau source reads `site.gauge`,
and SIM2 is averaged over the catchment each case draws.

A recipe is a version of the model. `reference` is `project.toml` as it is. `low_sy` is a file
of its own that inherits `project.toml`. `thin_soil` is `project.toml` with one key set inline,
`ru = "75 mm"`. A recipe file writes no `[sites]` of its own.

`[sites.run] parallel` is the number of solves side by side for the whole project.
`[sites.summary]` says what `summary/` gathers once the cases are done: the scores and
parameters put in the tables, the metric that picks the best case of each catchment, and the
figures of the cohort. These cases are simulations, so `best = "any"` ranks them all.

## How the files stack

A case reads `model.toml`, then `project.toml`, then its recipe, then the row of its catchment.
A table merges key by key, and a later file changes only the keys it writes. A list, such as
`[[display.figure]]` or `[[export]]`, is replaced whole by a file that writes it again. To add
to the list of a file below, write `[[display.figure__append]]` or `[[export__append]]`.
`__delete = true` removes an inherited key, and `__merge` merges two lists of tables by `id`,
`name` or `source`.

So the case `nancon-low_sy` draws six figures: the three of `model.toml`, the two that
`project.toml` appends, and the one that `low_sy.toml` appends. Its Sy is the 0.01 of
`low_sy.toml`, and the rest of its model is the one of `model.toml`. `hmp check project.toml`
checks every case, and `runs/<case>/config.resolved.toml` keeps the document each case ran.

## Commands

From this folder:

```bash
hmp check project.toml
hmp run project.toml --dry-run
hmp run project.toml
hmp campaign collect .
python py2_explore_the_results.py
```

`hmp run project.toml --site flume` runs the three cases of one catchment, and `--only
nancon-low_sy` one case. A case already done with the same configuration is not solved again.
`python py1_plan_and_launch.py` does the first four commands from Python.

## What the runs give

The KGE of the discharge at each gauge, 2016 to 2020, with K = 5e-5 m/s everywhere:

| Catchment | Area | reference | low_sy | thin_soil |
|---|---|---|---|---|
| Nançon | 64.6 km² | 0.85 | 0.51 | 0.76 |
| Flume | 93.5 km² | 0.52 | 0.81 | 0.41 |
| Canut | 25.1 km² | 0.30 | 0.67 | 0.46 |
| Néal | 83.9 km² | 0.41 | 0.79 | 0.42 |

No single version fits the four catchments, which is what a calibration per catchment would
then look for. Scored on July to September alone, every case but the Nançon overestimates the
low flows by 220 to 2 900 %: the soil sends no recharge in summer, and the drains of the
model keep a flow the gauges do not see. The runs write their figures and exports under `runs/<case>/`, and
`summary/` holds the tables `by_case` and `by_site`, the map and the distribution of the KGE,
and a report. `py2_explore_the_results.py` writes its figures under `summary/python/`.
