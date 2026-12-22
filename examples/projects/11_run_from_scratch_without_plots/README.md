# Example 11: run from scratch, without a single figure

The Canut catchment (Ille-et-Vilaine), 24.9 km2, cut out of a regional 75 m DEM from its outlet.
Steady state under 350 mm/year of recharge, a 50 m aquifer in three layers of the same thickness,
a K of 1e-5 m/s and a Sy of 0.01 everywhere, seepage at the ground surface, and particles.
MODFLOW 6 solves the flow and its PRT follows the water. A run takes about 40 s.

Nothing is drawn. There is no `[figures]` section in `project.toml`, and the script draws nothing
either. The run exists for the files it leaves behind, which is what a batch job on a machine
with no screen needs.

## The files and the commands

- `project.toml`: the model and its exports, with no `[figures]` section.
- `py1_run.py`: plays `project.toml` one step at a time with `hmp.prepare`. It prints the site,
  the DEM, the mesh and the three layers the solver reads, then solves and keeps the model as a
  run. From the run it prints the water table, the seepage share and the discharge at the outlet,
  lists the exports, and reads the tables and the particle tracks back, without solving. Its name
  has no `plot` in it because it draws no figure.

From this folder: `hmp run project.toml`, then `python py1_run.py`, and `hmp export
canut_example_11 --list` to see the exports.

## The model

The written outlet lies off the flow network, so it moves 89 m onto it. The domain is the box
around the catchment widened by 10 % of the square root of its area, 73 rows by 128 columns of
75 m. The three layers are 16.7 m thick on average, and every cell drains at the ground surface
with a conductance that follows K.

With these values the mean water table is 6.3 m under the ground over the catchment, 9.4 % of its
cells seep, and the outlet gives 23 900 m3/day, 0.277 m3/s, which matches the recharge over the
catchment. The water balance closes to 2e-4 %.

## The particles

PRT tracks forward only. One particle starts at mid-height of the water column of each cell of the box and travels with
the flow until it leaves the aquifer, most of them in a seepage cell. The porosity is 1 %, so the
times are short. Of the 9344 particles, 92 leave at once. Half of the 9252 others leave within
1.7 years and nine in ten within 9 years. The mean, 6.3 years, says little here: a few particles
cross flat ground where the water hardly moves and take up to 308 years.

## What a run writes

- `runs/canut_example_11/exports/`: the catchment and its box as GeoPackage, the DEM, the water
  table, its depth, the seepage cells and the drain flow as GeoTIFF, the same fields in one
  NetCDF file, the water budget and the discharge as CSV, and the pathlines as GeoPackage, one
  line per particle with its travel time in seconds. Every file opens in QGIS or a spreadsheet.
- `fields.zarr` and `tables/` in the same folder hold the whole run, so any field or table can be
  read again later, with `hmp export`, with `run.field`, `run.table` or `run.series`, without
  solving.
