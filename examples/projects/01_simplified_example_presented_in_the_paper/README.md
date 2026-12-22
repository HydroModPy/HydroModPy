# Example 01: the Canut catchment, the case of the paper

The Canut catchment (Ille-et-Vilaine), 24.9 km2 cut out of the regional 75 m DEM. Steady state under
350 mm/year of recharge, a 50 m aquifer in five layers that thicken with depth, K and Sy that fall
as exp(-depth / 20 m), seepage at the ground surface, and particles that show where the seepage
water comes from. MODFLOW 6 solves the flow and its PRT tracks the particles. A run takes about
three minutes.

## The files and the commands

- `project.toml`: the model, its figures and its exports.
- `py1_run_and_plot.py`: prepares the project, reads the record of the gauge, prints the five layers
  and their K, solves half the recharge in memory, then keeps the run, reads it and asks it two
  figures and the travel times.
- `py2_without_a_toml.py`: the same model in Python only, no TOML (last section).

The DEM, the mapped streams and the gauge come from the shared `data/` folder; the model reads only
the DEM. From this folder: `hmp check project.toml`, `hmp run project.toml`, `python
py1_run_and_plot.py`, `python py2_without_a_toml.py`.

`py1` also draws the gauge record and two figures of the run into `summary/figures/`. The run writes
its figures under `runs/canut_example_01/figures/` (catchment card, relief under the mesh, K and Sy
sections, water table, depth with seepage, north-south section, drain flow and its accumulation,
particle tracks, residence times) and its exports under `exports/` (GeoPackages, the DEM, four
fields as GeoTIFF, one line per particle, the budget as CSV).

## The numbers

The water table runs from 45.5 to 138.9 m, the discharge at the outlet is 24431 m3/day (0.283 m3/s),
the water balance error is -0.0005 %, and 10 % of the catchment seeps. The gauge reads 0.72 mm/day
on average over 1990-2019. The five layers read K from 2e-5 m/s at the top to 4.3e-6 m/s at the base;
half the recharge lowers the top of the water table from 138.9 to 133.6 m. The 9344 particles left
the aquifer, median travel time 0.5 year.

## The same model without a TOML

HydroModPy 1 built this catchment with a script, through a `Watershed` object. `py2_without_a_toml.py`
writes the same tables as one dict:

```python
project = hmp.config.from_dict(PROJECT, HERE)       # PROJECT is the dict of the tables
prepared = hmp.prepare(project)                     # site, data, mesh, Model
run = hmp.run(project)                              # the run under runs/
K = model.K.copy(); K[:, cells_of_one_geology] /= 10
run2 = hmp.run(changed, model=dataclasses.replace(model, K=K))   # the same tables, another name
diff = run2.field("water_table_altitude") - run.field("water_table_altitude")
```

Under the quartzite, the geology of the catchment (7902 of the 9344 cells of the box), the water
table rises by 5.37 m on average (4.44 m over the box): a K ten times smaller needs a steeper water
table to carry the same recharge. The change goes from -6.57 to +19.13 m, the drops being on the
cells beside the quartzite, which receive less water from it.
