# Example 12: four catchments of Brittany in one project

Can one project run on four headwaters of Brittany at once, every input from a public
service? `project.toml` crosses the model with `catchments.csv`: name, place, gauge and
outlet come from a row, each catchment is played as a case under `runs/<site>/`. A 30 m
aquifer under the 25 m IGN DEM averaged to 75 m cells, drained at the ground surface,
monthly 2015-2020, first month steady. Recharge and runoff are the SIM2 grid times one
factor F so their mean matches the gauge; the discharge is the daily QmnJ of each
Hub'Eau gauge, the mapped streams the BD Topage. MODFLOW 6 solves it.

## Commands, from this folder

```bash
CACHE=$(python -c "from hydromodpy.platform import cache_dir; print(cache_dir())")
hmp check project.toml
hmp run project.toml --data-root "$CACHE"                       # one run per catchment
hmp check run_calibration.toml --inputs --data-root "$CACHE"    # plan of the 4 calibrations
hmp run run_calibration.toml --data-root "$CACHE"               # K then Sy on each catchment
python py1_plan_and_launch.py && python py2_explore_the_results.py
```

`--data-root` sends the downloads to the shared cache of the library, so the example keeps
no `data/` folder of its own. Without it the data root is the project folder and the first
run downloads the DEM archives of the departments there, 1.4 GB, and so does
`hmp check --inputs`, which prepares every phase and reads every input. The first run needs the network once;
after it the example replays offline.

## What one sees
The check lists 8 rows, phase `k` then `sy` on each catchment, 14 trials each. The
campaign writes `campaigns/four_catchments.parquet`, each case its run. A run takes 1.5
to 4.5 min on 75 m cells (9 398 to 36 456) and closes its mass balance within 2e-4 %:

| catchment | area (km2) | wall (s) | head, last step (m) | discharge mean [min, max] (m3/s) | NSE log 2016-2020 |
|---|---|---|---|---|---|
| nancon | 64.6 | 251 | 96.0 - 208.4 | 0.653 [0.239, 2.225] | 0.88 |
| flume | 93.5 | 262 | 37.5 - 142.0 | 0.550 [0.244, 1.666] | 0.29 |
| canut | 25.1 | 80 | 45.0 - 138.0 | 0.194 [0.073, 0.771] | -0.02 |
| horn | 38.3 | 173 | 37.6 - 127.4 | 0.652 [0.206, 2.260] | 0.91 |

The Nançon gauge reads 0.663 m3/s on average over 2015-2020 and F = 0.88 brings the
simulated mean to 0.653 m3/s. With the uniform K = 1e-5 m/s and Sy = 0.01 the Nançon and
the Horn fit, the Flume and the Canut do not: that is what `run_calibration.toml` is for, K on the mapped
streams in a steady state then Sy on the gauged discharge of 2016-2020, in one session
under `sessions/`; `py2_explore_the_results.py` prints the values found as `model.K` and
`model.Sy` columns, ready to copy into `catchments.csv`. Each case draws its id card,
hydrograph and stream network in `runs/<site>/figures/`, its discharge, records, catchment
and mapped streams in `runs/<site>/exports/`.

- `py1_plan_and_launch.py` looks inside one catchment, changes the Model once with `dataclasses.replace(model, K=...)`, then launches the four cases.
- `py2_explore_the_results.py` reads the campaign back: table, scores, one run, the figures of the library, the calibration session.
