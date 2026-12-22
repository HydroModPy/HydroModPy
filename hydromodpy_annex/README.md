# hydromodpy_annex

Code that serves HydroModPy workflows but is not in the wheel. It reads `hydromodpy`, and
`hydromodpy` never reads it: `tests/architecture/test_annex_one_way.py` holds that rule.

It installs from a checkout, beside the package:

```bash
pip install -e hydromodpy_annex
```

The export views are the one part reached from `hmp`: `export/stac.py` and `export/prov.py`
hold the two `Format` writers of the export port, and `hydromodpy_annex/pyproject.toml`
declares them on the `hydromodpy.export.format` entry-point group, so `hmp export` finds
them without `hydromodpy` ever importing the annex.

| module | what it holds | one call |
|---|---|---|
| `export/stac.py` | the STAC view of a run or a campaign of runs, on the export port | `hmp export <run> run --format stac` |
| `export/prov.py` | the standalone PROV-O view of a sealed run | `hmp export <run> run --format prov` |
| `pyhelp/` | the HELP recharge model, its cells from a DEM and its weather from CSV or ERA5 | `run(grid, weather, workdir)`, in a script under `if __name__ == "__main__":` |
| `catchment_scan.py` | the outlets of a DEM whose catchment reaches a wanted size, and their polygons | `find_catchments(dem, min_area=5)` |
| `hcdm.py` | the HCDM inversion of the equivalent conductivity of catchments on their lithologies (E. Baioni) | `lithology_conductivity(K_eq, shares, names)` |
| `pathlines.py` | the particle paths of a run: lines, endpoints, filters, flux weights, residence times | `paths(run)` |

## `pathlines.py`, one call per question

```python
from hydromodpy.runs import open
from hydromodpy_annex import pathlines as pl

run = open("runs/hillslope_example_08")
lines = pl.paths(run)  # one LineString per particle, with its travel time
ends = pl.endpoints(run, at="end")  # where the water of each particle leaves, with its cell
kept = pl.filter_paths(
    run, filters=pl.PathFilters(min_time_s=1.0, seepage_exit=True, n_random=100, seed=42)
)
w = pl.weights(run, lines)  # the flux each path carries, m3/s
rtd = pl.residence_times(run, kept, w)  # weighted mean, quantiles and density of the times
lines["flux_m3_s"] = w.to_numpy()
lines.to_file("paths.shp")  # the files are written by the caller
```

The start of a path is where its water enters the aquifer and the exit is where it leaves,
with a forward or a backward tracking. The flux of a path is the recharge of its start cell,
less what that cell gives back to the surface, shared by the paths that start there. The figure
`residence_times` weighs the particles the same way.

## The old TIFF maps of a MODFLOW-NWT run, and what gives them now

The annex no longer writes rasters beside the solver: a run holds its fields and exports,
and `run.export(...)` writes the maps. On the oracle case `projects/island_nwt` (31 x 31
cells, 3 periods), the largest difference over the 961 cells and the 3 periods between
the old TIFF and the export is:

| old map (`_postprocess/_rasters/`) | call on the run | largest difference |
|---|---|---|
| `watertable_elevation_t(i).tif` | `run.export("water_table_altitude", format="geotiff")` | 0.0 m |
| `watertable_depth_t(i).tif` | `run.export("water_table_depth", format="geotiff")` | 1.0 m, only where the old map went negative (the water table above ground); the new one clamps at 0 and `seepage_mask` carries the outcrop. 4.9e-6 m elsewhere |
| `seepage_areas_t(i).tif` | `run.export("seepage_mask", format="geotiff")` | 0.0 |
| `outflow_drain_t(i).tif` | `run.export("drain_outflow", format="geotiff")` | 0.0 m3/s |
| `outlet_discharge_east_side_m3_s` | sum over the east-column cells of `max(-run.field("budget_constant_head"), 0)` | 0.0 m3/s (both 0 here) |
| `groundwater_storage_t(i).tif` | `(run.field("water_table_altitude") - run.field("layer_bottom")) * run.field("cell_area") * Sy` | 4.6e-5 m3 on values of 232 to 463 m3 (the float32 of the old TIFF) |
| `accumulation_flux_t(i).tif` | `run.export("drain_outflow_accumulated", format="geotiff")` (or `groundwater_release_accumulated`) | routed on the stored descent, no separate engine; zero on island_nwt, whose island releases through its constant-head rim, not a release term |
| `persistency_index_t(-).tif` | the share of periods with `drain_outflow_accumulated > 0`, per cell | would need a derived field that binarizes it |
| `intermittency_{yearly,monthly,weekly,daily}` | the same share over windows of 1, 12, 52, 365 periods | same, over `every="year"`/`"month"` groups |
| `groundwater_flux_t(i).tif` (|q| of the face flows) | no field gives it on a NWT run: the solver would have to store `connection_flow` (MODFLOW 6 does, and `specific_discharge_x/y/z` are there) | not given |
