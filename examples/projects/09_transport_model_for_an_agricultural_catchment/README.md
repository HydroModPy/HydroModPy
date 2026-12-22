# Example 09: nitrate in the aquifer of an agricultural catchment

How fast does nitrate leave an aquifer through its streams when the recharge stops? The
Kervidy catchment at Naizin (Morbihan), 5.0 km2 of farmland cut out of a 25 m DEM, in a box of
134 by 165 cells. A synthetic drought year 2003 in 52 weekly periods: 2 mm/day of recharge in
January, February, November and December, none from March to October. The aquifer sits on a
flat base at sea level, in ten layers, with K and Sy falling with depth. The nitrate starts at
100 mg/L, the recharge brings 50 mg/L, and it decays with a mean life of two years. MODFLOW 6
solves the flow, its GWT model carries the nitrate and its PRT model tracks 2000 particles.

From this folder:

```bash
hmp check project.toml
hmp run project.toml
python py1_run_and_plot.py
```

The run takes about three quarters of an hour: MODFLOW 6 solves the flow three times, alone,
then beside GWT, which is the longest part, then beside PRT. The script reads the run back and
solves nothing again. It prints the forcing, the ten layers, the water table, the seepage and
the discharge week by week, and the nitrate and travel times below.

## What one sees
The water table runs from 86.7 to 136.2 m. The simulated discharge is 0.038 m3/s on average,
between 0.005 and 0.120 m3/s, and the water balance closes within 0.007 %. The streams shrink as
the drought goes on: the seepage cells go from about 5 % of the catchment in the wet season to
0.5 % at the end of October, while the mean water-table depth goes from about 2 m to 6.8 m.

The gauge runs dry from July to November and the model does not: it keeps 0.005 to 0.01 m3/s.
It also misses the winter peaks. The NSE of the log discharge is 0.20. The recharge is synthetic
while the gauge is that of the real 2003, so this score says nothing about K and Sy.

The mean nitrate of the seepage cells is 98 mg/L in early January and 74 mg/L in early March,
diluted by the recharge. It then falls slowly through the dry months, 68 mg/L at the end of May
and 56 mg/L at the end of October, because the old water decays. The second wet season brings
it to 49 mg/L at the end of December.

The travel time of a particle is the time its water needs to reach a stream from the cell where
it entered. Half of the particles leave within 0.44 year and nine in ten within 1.8 years, so
most of the water that feeds the streams is young.

## What a run writes
- `runs/naizin_example_09/figures/`: the catchment card, the mesh on the relief, the discharge
  against the gauge, the weekly budget, the water-table depth, the seepage frequency, the
  nitrate of the seepage cells and a section of it, and the travel time of each cell.
- `runs/naizin_example_09/exports/`: the catchment and the streams as GeoPackage, the fields as
  GeoTIFF, the discharge, the records and the budget as CSV, and the pathlines as GeoPackage,
  one line per particle with its travel time in seconds.
- `summary/figures/`: the nitrate week by week and the June map that the script draws.
