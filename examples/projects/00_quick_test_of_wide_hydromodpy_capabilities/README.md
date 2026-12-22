# Example 00: a quick tour on the Aber catchment

The Aber catchment (Finistere), 2.4 km2 (426 cells) cut out of the regional 75 m DEM, upstream of
the outlet. One year 2017 in monthly periods, the first one steady, a 50 m aquifer, seepage at the
ground surface, two pumping wells and particles that show where the seepage water comes from.
MODFLOW 6 solves the flow and its PRT tracks the particles. `hmp run project.toml` takes about one
minute.

## The files

- `project.toml`: the run, the site, the data, the model, the particles, the figures and the
  exports.
- `py1_run_and_plot.py`: prepares the project and looks at the site, the mesh, the Model and the
  wells, solves two values of K in memory, then keeps the run of the file, reads it (head,
  discharge, budgets, water balance error) and asks it two figures.

The DEM and the mapped streams are read from the shared `data/` folder. The recharge and the
pumping rates are written in `project.toml`.

## Commands

From this folder:

```bash
hmp check project.toml
hmp run project.toml
python py1_run_and_plot.py
```

## What a run writes

- `runs/aber_example_00/figures/`: the catchment card, the relief under the mesh, the water-table
  depth and the seepage cells in January, the section through the two wells, the share of the year
  each cell seeps, the particle tracks alone, over the travel time and over the depth, the
  residence times, and the monthly water budget.
- `runs/aber_example_00/exports/`: the catchment, its box and the mapped streams as GeoPackage, the
  DEM, the head, the depth and the seepage cells of January as GeoTIFF, the twelve months of the
  same three fields in `watertable_2017.nc`, the discharge and the budgets as CSV, and one
  line per particle as GeoPackage.
- `summary/figures/`: the two figures the script asks for, outside the sealed run.

## The numbers

The box is 28 x 35 cells of 75 m. In January the head runs from 50.88 to 62.84 m, mean 59.13 m. The
discharge at the outlet peaks at 0.0396 m3/s in March 2017 and falls to 0.0036 m3/s in January 2018;
40 cells seep in January. The water balance error stays under 0.0011 % every month. With K times
five, solved in memory, the mean water table drops from 59.71 to 56.70 m.
