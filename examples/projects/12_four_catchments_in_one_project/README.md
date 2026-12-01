# Example 12: four catchments in one project

Four catchments of Brittany, the Nançon, the Flume, the Canut and the Horn, run in one
`[sites]` project from a table of their outlets. Every input comes from a public API: the
BD ALTI of the IGN for the DEM, BD Topage for the streams, Hub'Eau for the discharge, and the
SIM2 recharge and runoff of Météo-France, closed on the gauge of each catchment. Each catchment
is simulated once and calibrated once, K then Sy, so the project holds eight cases, solved
monthly from 2015 to 2020 by MODFLOW 6. A run takes about twenty minutes, downloads included.

## The files

- `catchments.csv`: one row per catchment, its name, label, Hub'Eau gauge and outlet, and two
  columns `K` and `Sy` the simulation reads.
- `model.toml`: the model the four catchments share, its data, three figures and two exports.
  It names no catchment, so it is not a run on its own.
- `project.toml`: the project. It inherits `model.toml` and adds the `[sites]` table, the two
  recipes, what `summary/` gathers, and one figure and one export.
- `simulation.toml`: the recipe `simulation`, one run of the model on each catchment.
- `calibration.toml`: the recipe `calibration`, K then Sy on each catchment.
- `py1_plan_and_launch.py`: reads the table, resolves the plan, opens one case in a `hmp.Lab`
  to look at its data before any solve, launches the cases and writes `summary/`.
- `py2_explore_the_results.py`: reads the cases back, the scores, a calibration session, the
  series, figures of HydroModPy and one of its own.

## How a `[sites]` project works

A `[sites]` project crosses a table of catchments with a set of recipes. Each pair is a case
named `<site>-<recipe>`, run in its own process. Here 4 catchments and 2 recipes give 8 cases,
from `nancon-simulation` to `horn-calibration`.

The table has free columns. `[sites.bind]` says which key of the configuration each column
fills, so the row of the Flume writes `site.gauge = "J721401001"` and its outlet into both
cases of the Flume. The data sources name no station: the Hub'Eau source reads `site.gauge`,
and SIM2 is averaged over the catchment each case draws.

A recipe is a file that inherits `project.toml`. `simulation.toml` binds two more columns, `K`
and `Sy`, for its own cases only. Write a value in a cell and the simulation of that catchment
runs with it, for instance the K and Sy its calibration found, which `summary/by_site.csv`
lists. An empty cell keeps the value of `model.toml`. `calibration.toml` turns the workflow
into a calibration: K first in steady state on the mapped network, then Sy month by month on
the log of the discharge, each in a Latin hypercube of two levels (`lhs_zoom`).

`[data.volume_closure] factor = "gauge"` multiplies the SIM2 recharge and runoff of each
catchment by one factor F, the gauged discharge over their sum on 2015-2020. Each run prints
F and keeps it under `checks.volume_closure` of its manifest. PBIAS scored on that window then
says little, since the volume was set from the gauge.

`[sites.run] parallel` is the number of solves side by side for the whole project, a
calibration counting its own `[calibration] parallel`. `[sites.summary]` says what `summary/`
gathers: the scores and parameters put in the tables, the metric that picks the best case of
each catchment, and the figures of the cohort. `best = "any"` ranks the simulations with the
runs the calibrations kept.

## How the files stack

A case reads `model.toml`, then `project.toml`, then its recipe, then the row of its catchment.
A table merges key by key, and a later file changes only the keys it writes. A list, such as
`[[display.figure]]` or `[[export]]`, is replaced whole by a file that writes it again. To add
to the list of a file below, write `[[display.figure__append]]` or `[[export__append]]`.
`__delete = true` removes an inherited key, and `__merge` merges two lists of tables by `id`,
`name` or `source`.

So a calibration case draws six figures: the three of `model.toml`, the two that
`project.toml` appends, and the progress of the search that `calibration.toml` appends.
`hmp check project.toml` checks every case, and `runs/<case>/config.resolved.toml` keeps the
document each case ran.

## Commands

From this folder:

```bash
hmp check project.toml
hmp run project.toml --dry-run
hmp run project.toml
python py2_explore_the_results.py
```

`hmp run project.toml` runs the eight cases and writes `summary/`. `hmp run simulation.toml`
runs the four simulations alone and `hmp run calibration.toml` the four calibrations alone.
`--site flume` keeps the cases of one catchment, and `--only flume-calibration` one case. A
case already done with the same configuration is not solved again.
`python py1_plan_and_launch.py` does the same from Python.

## What the runs give

The factor F of each catchment, then the KGE of the discharge at its gauge on 2016 to 2020, for
the simulation at K = 1e-5 m/s and Sy = 0.01 and for the run the calibration kept:

| Catchment | F | simulation | calibration | K (m/s) | Sy |
|---|---|---|---|---|---|
| Nançon | 0.91 | 0.90 | 0.88 | 4.9e-6 | 0.0026 |
| Flume | 0.71 | 0.42 | 0.60 | 4.9e-6 | 0.0011 |
| Canut | 0.99 | 0.45 | 0.60 | 7.3e-6 | 0.0012 |
| Horn | 1.10 | 0.82 | 0.97 | 1.3e-5 | 0.019 |

The calibration is scored on the log of the discharge, so its KGE can fall below the one of
the simulation, as on the Nançon. On the Flume and the Canut, Sy stops at the lower bound of
its search, 1e-3: the discharge asks for less storage than the bounds allow, so Sy is not
identified there. Copy the K and Sy of a catchment into its row of
`catchments.csv` and `hmp run simulation.toml` runs it again with them.

## What the runs write

Each case writes its figures and exports under `runs/<case>/`, and a calibration its trials
under `sessions/<case>/`. `summary/` holds the tables `by_case` and `by_site`, the map and the
distribution of the KGE of the best case of each catchment, and a report.
`py2_explore_the_results.py` writes its figures under `summary/python/`.
