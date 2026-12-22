# Example 12: four catchments of Brittany in one project

Four catchments of Brittany, one model, every input from a public service: `project.toml`
crosses the model of `model.toml` with the table `catchments.csv`, and each row is a case run
in its own process. `calibration.toml` fits K then Sy on each catchment, `simulation.toml`
runs the model with the values the calibration found.

The inputs are downloaded at the first run and kept in the data cache: the 25 m DEM and the
mapped streams of the national services, the daily discharge of each gauge, and the climate
grid that gives the recharge and the runoff. They are not in this repository, so the example
needs one online run before it can be replayed offline.

## The files

- `model.toml`: the model the four catchments share. It names no catchment.
- `project.toml`: inherits `model.toml`, adds the `[sites]` table and the machine.
- `catchments.csv`: one row per catchment: its name, its label, its gauge, the coordinates of
  its outlet, and the columns `model.K` and `model.Sy` for a former calibration.
- `calibration.toml`: inherits `project.toml`, fits K then Sy on each catchment.
- `simulation.toml`: inherits `project.toml`, one run per catchment with the K and Sy of its row.

## Commands

From this folder:

```bash
hmp calibrate calibration.toml --list-phases   # the 8 phase-site rows, nothing solved
hmp calibrate calibration.toml                  # the 4 calibrations, one session
hmp run simulation.toml                         # one run per catchment
```

`hmp calibrate calibration.toml --dry-run` prepares every phase of every site and prints the
plan without solving anything; it needs the downloads above.

## The model

A 30 m aquifer in one layer under the 25 m DEM averaged to 75 m cells, drained at the ground
surface of every cell, K, Sy and Ss uniform, monthly from 2015 to 2020. The first month is
steady, under the mean recharge of the six years. The recharge and the runoff are those of the
climate grid, averaged over the catchment and multiplied by one factor F, the gauged discharge
over their sum, so the model starts from the volume the gauge measured.

## The calibration

`calibration.toml` fits K on the mapped streams of each catchment, in steady state, then Sy on
the gauged discharge of 2016-2020, month by month, with the K the first phase found. Each phase
is a Latin hypercube in two levels: 8 points over the bounds, then 6 in the zone the trials
within 5 % of the best one left. The session writes one folder under `sessions/`: `trials.jsonl`
with every trial, `session.json` with the values found and their width, and `report.md` in words.
Copy the values of the report into the `model.K` and `model.Sy` columns of `catchments.csv` to
run `simulation.toml` with them.
