# Example 04: the seepage network of the Nançon through the seasons

The Nançon catchment at Lécousse (Ille-et-Vilaine, 65 km2), cut out of a regional 75 m DEM:
172 x 157 cells around the catchment widened by 10 % of the square root of its area. A monthly
transient run from 2000 to 2002, a 30 m aquifer in one layer, seepage at the ground surface,
and the recharge and runoff of the catchment. As the recharge swings between wet winters and
dry summers, the seepage cells spread out and draw back. MODFLOW 6 solves the flow. A run takes
about a minute and a half.

## Commands

From this folder:

```bash
hmp check project.toml
hmp run project.toml
python py1_run_and_plot.py
```

## What comes out

`runs/nancon_intermittence_mf6/` holds the run: `fields.zarr` (the head, the water table, the
seepage mask, the budget terms of every month), `tables/` (`timeseries` with the discharge,
`budgets`, `mass_balance`, `metrics`), `figures/` (the card of the catchment, the ground with
the mesh, the water-table depth with the seepage cells in October 2002, the section from south
to north, the share of the 36 months each cell seeps, the discharge against the gauge on a log
axis, the network expansion, the water budget), and `exports/` (the catchment and the mapped
streams as GeoPackage, the depth and the seepage cells of October 2002 as GeoTIFF, the
discharge and the budget as CSV). `summary/figures/` holds the figures the script asks for
again from Python.

## What one reads in the run

Over the 36 months the water table ranges from 95.71 to 208.73 m and the discharge from 0.367
to 2.538 m3/s. The water balance closes to 2.3e-05 % at the worst month. The NSE of the
discharge against the gauge is 0.88 over the whole run, 0.966 on 2001-2002 once the spin-up
year 2000 is left out. The catchment seeps the least in September and October 2002 (1.6 %
of its cells) and the most in January 2001 (7.0 %): the network breathes with the recharge.

## The script

`py1_run_and_plot.py` plays the project one step at a time: the site, the records of the
gauge, the mesh, the Model with its recharge on the cells, then `hmp.run`. It reads the run
(`run.field`, `run.series`, `run.table`, `run.score`) and draws four figures with
`hmp.figures.*`. Then it changes one thing by hand, the Sy of the Model, with
`dataclasses.replace(model, Sy=...)`, and keeps a run for each value: `nancon_sy_small`
(Sy = 0.001, with `run.substeps = 4` because the water table then moves by metres in a month) and
`nancon_sy_large` (Sy = 0.3). The scores are on 2001-2002:

| Sy | fewest seepage cells | most seepage cells | NSE | NSE of the logarithms |
|---|---|---|---|---|
| 0.001 | 0.2 % in September 2001 | 9.5 % in November 2000 | 0.648 | -0.332 |
| 0.05 | 1.6 % in September 2002 | 7.0 % in January 2001 | 0.966 | 0.916 |
| 0.3 | 3.2 % in October 2002 | 6.8 % in January 2000 | 0.575 | 0.113 |

A small Sy lets the network follow each month, and a large one smooths the year: the storage damps
the winter peaks and feeds the summer flow.
