# Example 03: the stream network a water table feeds

The Canut catchment (Ille-et-Vilaine), 24.9 km2 cut out of the regional 75 m DEM. Steady state under
1.17 mm/day of recharge, a 50 m aquifer in five layers of 10 m, seepage at the ground surface.
Where the water table reaches the ground the aquifer seeps, and the seepage cells draw a network
beside the mapped one. Its size depends on K. MODFLOW 6 solves the flow. `hmp run project.toml`
takes about one minute.

## The files

- `project.toml`: the model with K = 1e-5 m/s, its figures and its exports.
- `py1_run_and_plot.py`: prepares the project, then gives K ten values from 1e-8 to 1e-3 m/s, each
  solved in memory in a few seconds. It keeps the share of the catchment that seeps, the mean
  water-table depth and the discharge of each, draws the share against K, then keeps three values
  as runs, 4.6e-7, 1e-5 and 2.8e-4 m/s, and draws the seepage cells under the mapped streams and a
  section of the water table for each.

The DEM and the mapped streams are read from the shared `data/` folder. The model reads only the
DEM.

## Commands

From this folder:

```bash
hmp check project.toml
hmp run project.toml
python py1_run_and_plot.py
```

The script takes about five minutes and keeps three runs, `canut_k_low`, `canut_example_03` and
`canut_k_high`.

## What a run writes

- `runs/canut_example_03/figures/`: the catchment card, the relief under the mesh, the water-table
  depth with the seepage cells, a section from north to south, the seepage cells under the mapped
  streams, the flow they carry downstream, and where the two networks agree, cell by cell.
- `runs/canut_example_03/exports/`: the catchment and the mapped streams as GeoPackage, and the
  water table, its depth and the seepage cells as GeoTIFF.
- `summary/figures/`: the sweep and the figures of the three runs, outside the sealed runs.

## The numbers

At K = 1e-5 m/s the water table runs from 45.5 to 139.0 m, the discharge at the outlet is 29461
m3/day, the water balance error is -0.0005 %, and 11.3 % of the catchment seeps. Under 1e-7 m/s
the aquifer cannot carry the recharge and the whole catchment seeps; at 1e-3 m/s it carries it all
under the ground and no cell seeps. Between the two, the seepage share falls from 100 % to 0 % as K
rises, and the mean water-table depth grows from 0 to 28.1 m.
