# Example 02: a conceptual relief, and the main features on it

A conceptual relief of 5 km by 5 km at 75 m, taken whole as the domain because `[site]` names no
outlet, no bbox and no polygon: every cell with an elevation is a cell of the model, 2478 of the
4489. Steady state, a recharge that changes from cell to cell, an aquifer whose base mirrors the
relief under sea level (base = -top), ten layers that thicken with depth, K in three bands of
depth, seepage at the ground surface, and particles. MODFLOW 6 solves the flow and its PRT tracks
the particles. `hmp run project.toml` takes about one minute.

## The files

- `project.toml`: the model, its figures and its exports.
- `py1_run_and_plot.py`: prepares the project, prints the range of the recharge map and the ten
  layers with their bands of K, solves in memory, tries the mean recharge everywhere and then one
  K over the whole depth, and says how the water table answers. The run kept is the run of
  `project.toml`; it also asks it one more section.

The DEM, the base of the aquifer and the recharge map are read from the shared `data/` folder:
`conceptual_dem.tif`, `substratum/conceptual_base.tif` (-top in each cell) and
`recharge/recharge_conceptual.tif` (one value per cell, drawn at random between 0 and 100 mm per
month).

## Commands

From this folder:

```bash
hmp check project.toml
hmp run project.toml
python py1_run_and_plot.py
```

## What a run writes

- `runs/conceptual_example_02/figures/`: the relief under the mesh, the recharge, K from west to
  east, the water table, its depth with the seepage cells, a section from west to east, the drain
  flow and the flow it accumulates, the particle tracks and the residence times.
- `runs/conceptual_example_02/exports/`: the domain as GeoPackage, the water table, its depth, the
  seepage cells and the drain flow as GeoTIFF, the budget as CSV, and the
  pathlines as GeoPackage, one line per particle with its travel time in seconds.
- `summary/figures/`: the section the script asks for.

## The numbers

The recharge map runs from 0 to 3.33 mm/day, 1.67 mm/day on average. The water table runs from 39.4
to 93.7 m, and the water balance error is -0.0003 %. The domain has no single outlet: its drains
take the whole recharge, 23126 m3/day, and the largest basin, 1584 of the 2478 cells, takes
15136 m3/day of it. The script and the discharge of the run read that basin. Each layer takes the
band of K of its base, so layer 4, which ends below 30 m under 78 % of the cells, holds 1e-7 m/s
there and 1e-5 m/s in the other 22 %. The mean recharge everywhere gives a
mean water table of 74.89 m and 15441 m3/day; one K of 1e-5 m/s over the whole depth gives 69.13 m
and 15737 m3/day.
