# Example 06: particle tracking and residence times on the Lasset catchment

The Lasset catchment (Pyrenees), 3.8 km2 cut out of a regional 75 m DEM, widened by 50 % of the
square root of its area: 66 x 52 cells. Steady state under 1.17 mm/day of recharge. The base of
the aquifer is flat at 1000 m, so it is 120 m thick under the valleys and more than 1300 m under
the crests, cut in ten layers that each are 1.5 times thicker than the one above. K is 1e-6 m/s
at the ground surface and falls as exp(-depth / 50 m) to a floor four decades lower. Every cell
drains at the ground surface. MODFLOW 6 solves the flow and its PRT tracks one particle per cell
of the box, with a porosity of 1 %. A run takes about 40 s.

## Commands

From this folder:

```bash
hmp check project.toml
hmp run project.toml
python py1_run_and_plot.py
```

## The model and the particles

The first layer is 6.6 m thick on average and the last 254 m; K reads 1e-6 m/s in the first layer
and 6.2e-10 m/s in the last. The water table ranges from 1117 to 2216 m, 34.4 m under the ground
on average, and seeps in 14.5 % of the cells of the box. The discharge at the outlet is 4199
m3/day and the water balance closes to 5.7e-06 %.

PRT tracks forward only: one particle starts in the top layer under each cell, drops to the
water table where that layer is dry, and travels with the flow until it leaves the aquifer by the top face of a seepage cell. Its travel
time is the time its water needs to go from the cell where it entered to the stream. Of the 3432
particles, half have a travel time under 0.8 year, nine in ten under 8 years, and 3 are still in
the aquifer after 10000 years. The deep paths under the crests are long and the shallow ones
short, so the travel times spread over seven decades and their distribution departs from the
exponential law of a homogeneous aquifer, drawn as a dashed line by `figures/residence_times`.

`runs/lasset_example_06/` holds the run: `fields.zarr`, `tables/` (including `particle_tracks`),
`figures/` (the card of the catchment, the ground, the water table and its depth, the section,
the accumulated drain flow, the paths, the travel time of each cell, their distribution) and
`exports/` (the catchment and its box as GeoPackage, the DEM and the fields as GeoTIFF, the
budget as CSV, the pathlines as GeoPackage with their travel time in seconds).
`summary/figures/` holds the figures the script asks for again.

## The script

`py1_run_and_plot.py` plays the project one step at a time: the site, the mesh, the Model with
the thickness, the base depth and the K of each of the ten layers. It runs `project.toml`, reads
the run (`run.field`, `run.series`, `run.table`), draws five figures with `hmp.figures.*` and
counts the travel times from `hmp.figures.residence_times_table`. It ends with one change by
hand, `dataclasses.replace(model, K=...)` with the surface K in every layer: without the decay the
longest travel time falls from 10000 to 90 years but the median rises from 0.8 to 6.8 years.
