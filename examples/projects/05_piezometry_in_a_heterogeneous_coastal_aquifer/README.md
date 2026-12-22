# Example 05: piezometry in a heterogeneous coastal aquifer

The coastal aquifer of Gouville-sur-Mer (Manche), a strip of 3.3 km2 along the shore drawn by
hand on a 25 m DEM, the 135 x 40 cells of the DEM. HydroModPy 2 lost a row and a column of it, so
its recharge and its flow to the sea were about 3 % lower. One year 2016 in daily stress periods, one layer down to a
flat base at 20 m below sea level. The aquifer has two zones: a western strip along the shore
with K = 18.5 m/day and Sy = 0.08, and an eastern one inland with K = 95 m/day and Sy = 0.45. The
recharge changes every day and the sea level follows the tide. The 562 cells whose ground is at
or below the highest sea level of the year (2.94 m) are held at the sea level of the day, and
every other cell drains at the ground. 1 January is steady under the mean recharge and the mean
sea level, 0.519 m. The simulated head is put next to the daily record of the piezometer BSS
01423X0044/F4, in the western strip. MODFLOW 6 solves the flow. A run takes about 40 s.

## Commands

From this folder:

```bash
hmp check project.toml
hmp run project.toml
python py1_run_and_plot.py
```

The head at the piezometer is kept by `[run.points.GOUVILLE_F4]`: in Python,
`run.series("groundwater_level", station="GOUVILLE_F4")` gives it as a daily series, and the
measured record is in the table `records`.

## What one reads in the run

`runs/gouville_example_05/` holds the run: `fields.zarr`, `tables/`, `figures/` (the ground, the
two zones of K and Sy, the water-table depth on 1 January, in mid March and in mid October, the
two west-east sections, the daily budget) and `exports/` (the DEM, the head, the depth and the
seepage cells of the two dates as GeoTIFF, the 366 days in `watertable_2016.nc`, the budget).
`summary/figures/` holds the figures the script asks for again.

Over the year the head ranges from -2.04 to 6.67 m and the water balance closes to 0.19 % at the
worst day. The recharge brings 0.71 mm/day on average over the strip and the sea takes back
0.74 mm/day; the drains take almost nothing, because only the cells near the shore seep. At the
piezometer the simulated head follows the measured one with a correlation of 0.911 over 365
days, a mean gap of +0.20 m and a RMSE of 0.27 m, and it keeps the neap-spring wiggle of the
tide in summer.

## The script

`py1_run_and_plot.py` plays the project one step at a time: the site, the recharge, the sea
level and the piezometer record, then the Model with its two zones of K and Sy, its 562 sea cells
and its drains. It runs `project.toml`, reads the run (`run.field`, `run.table`, `run.series`)
and draws the piezometer with `hmp.figures.series`. Then it changes one thing by hand:
`dataclasses.replace(model, K=...)` with the mean K of the two zones over the whole strip, and
runs that model too. With one K everywhere the RMSE at the piezometer grows from 0.27 m to
1.53 m: the low-conductivity shore strip is what holds the water table up in winter.
