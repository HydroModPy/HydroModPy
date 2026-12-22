# Example 10: coupling with a land surface model on the Urse catchment

The Urse catchment (Switzerland, EPSG:2056), 6.2 km2 of Alpine grassland between 1860 and
3110 m. A land surface model computed the recharge: the annex `hydromodpy_annex/pyhelp` ran the
HELP column model cell by cell and `pyhelp.write_recharge` wrote the grid that
`../../data/recharge/recharge_pyhelp_urse.nc` holds, daily percolation below the root zone on 40
by 40 cells of 250 m over 2021-2023. This example models the groundwater flow that grid forces:
steady state, MODFLOW 6, one layer 50 m thick, K of 3.1e-6 m/s, seepage at the ground. A run
takes about 50 s, the calibration a little over a minute.

## The files and the commands

- `project.toml`: the model, its figures and its exports.
- `run_calibration_k.toml`: inherits `project.toml`, searches K on the mapped network.
- `py1_run_and_plot.py`: reads the PyHELP grid with the annex (daily, monthly, yearly totals),
  plays `project.toml` one step at a time with `hmp.prepare`, and solves with the K of the file,
  then ten times smaller and larger, to see the seepage follow K / recharge.

From this folder: `hmp run project.toml`, `python py1_run_and_plot.py`, and
`hmp calibrate run_calibration_k.toml --dry-run` then `--parallel 4`.

## The model and the recharge
The catchment is a polygon on the Swiss grid; the domain is the box around it widened by 20 %
of the square root of its area, cut on the 25 m DEM: 195 x 146 cells, 28 470 active. K is homogeneous, Sy is 0.01, Ss is 1e-5 m-1, and every cell drains at the ground surface
with a conductance C = K x cell area / 1 m, so the seepage extent depends on K / recharge. The
run declares a window even though it is steady: a gridded forcing is cut on the window of the
run before it is averaged, and without the window the cut is empty.

The recharge is zero from December to March, and in April of 2021 and 2022, then follows the rain and the melt: 685, 638 and
929 mm in 2021, 2022 and 2023, a mean of 750.9 mm/year, and each cell of the model takes the
value of the grid cell under it. With K = 3.1e-6 m/s the water table lies 32 m under the ground
over the catchment and reaches the ground in 3.0 % of its cells; the outlet gives 13 245 m3/day
and the balance closes to 5e-6 %. A K ten times smaller seeps in 30 % of the catchment, ten times
larger in 0.3 %.

## The calibration
`run_calibration_k.toml` compares the network the water table sustains with the mapped one: the
signed gap between the two, driven to zero by a bisection on K, which stops when the bracket of
K is 1 % wide: the gap jumps between two neighbouring values, a cell either seeps or not. It takes
14 trials and ends on K = 5.2e-6 m/s, a K / recharge of 217. The two networks then lie 170 m
apart, more than the 100 m the map can tell, so the value is coarse.

## What a run writes

- `runs/urse_example_10/figures/`: the catchment card, the mesh on the ground, the recharge, the
  water table, its depth, the seepage cells, the mapped and simulated network, a west-east section.
- `runs/urse_example_10/exports/`: the catchment and the mapped network as GeoPackage, the water
  table, its depth, the seepage cells and the recharge as NetCDF, the budget as CSV.
- `sessions/urse_example_10_k_calibration/`: the trials, `trials.jsonl`, `session.json`, `report.md`, and the
  best trial kept as a run under `runs/`. `summary/figures/`: the figures the script draws.
