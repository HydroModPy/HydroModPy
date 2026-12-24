# Model my catchment

You need HydroModPy ({doc}`install`) and one point, the outlet of your catchment. Pick the tab of
what you have. Each tab shows a whole project file, and `hmp init` writes it for you.

::::::{tab-set}

:::::{tab-item} I have a DEM

```bash
hmp init mine --start dem
cd mine
mkdir inputs          # put your DEM here, as inputs/dem.tif
```

```{hmp-starter} dem
```

```{table}
:widths: 24 34 42

| Key | What to write | Where to find it |
|---|---|---|
| {toml}`site.name` | A name for the catchment. | Your choice. |
| {toml}`site.outlet` | The x and y of the outlet, in the coordinate system of the DEM. | In QGIS, open the DEM, give the project the coordinate system of the DEM, and read the coordinates under the mouse at the bottom of the window. |
| {toml}`site.snap_window` | The side of the square in which the outlet may move to reach the river. | A few pixels of the DEM, 150 m for pixels of 50 m or less. |
| {toml}`site.buffer` | The margin of model kept around the catchment. | Keep it for a first run. |
| {toml}`data.dem` | The path of the DEM, from the folder of the file. | A GeoTIFF in a projected system, in metres, with square pixels. It must hold the whole catchment and its margin. |
| {toml}`model.thickness` | The depth of the aquifer. | A borehole or a report. 30 m is an assumption to test later. |
| {toml}`model.K` | The hydraulic conductivity of the rock. | A first guess. A calibration finds it later. |
| {toml}`model.recharge` | The water that reaches the water table, as a mean. | A recharge map, a report, or the rain minus the evapotranspiration and the runoff. |
| {toml}`model.drain` | `true`: the water leaves where the water table reaches the ground. | Keep it. |
```

:::::

:::::{tab-item} In France, without a file

```bash
hmp init mine --start france
cd mine
```

```{hmp-starter} france
```

```{table}
:widths: 24 34 42

| Key | What to write | Where to find it |
|---|---|---|
| {toml}`site.name` | A name for the catchment. | Your choice. |
| {toml}`site.outlet` | The x and y of the outlet, in Lambert 93. | In QGIS, with the project in Lambert 93 (EPSG:2154), read the coordinates under the mouse at the bottom of the window. |
| {toml}`site.snap_window` | The side of the square in which the outlet may move to reach the river. | 150 m suits the pixels of 25 m of the BD ALTI. |
| {toml}`run.start`, {toml}`run.end` | The years whose mean recharge the model takes. | Ten years or more give a mean that one dry year does not move. |
| {toml}`data.dem` | `"bdalti"`, the DEM of IGN. | Downloaded once, then kept in the project. |
| {toml}`data.recharge` | `"sim2"`, the drainage under the soil computed by Météo-France. | Downloaded once, then kept in the project. |
| {toml}`model.thickness` | The depth of the aquifer. | A borehole or a report. 30 m is an assumption to test later. |
| {toml}`model.K` | The hydraulic conductivity of the rock. | A first guess. A calibration finds it later. |
| {toml}`model.drain` | `true`: the water leaves where the water table reaches the ground. | Keep it. |
```

The first run needs the network.

:::::

:::::{tab-item} No data

```bash
hmp init mine --start synthetic
cd mine
```

```{hmp-starter} synthetic
```

```{table}
:widths: 24 34 42

| Key | What to write | Where to find it |
|---|---|---|
| {toml}`site.synthetic` | The size, the cells and the shape of an invented ground. | Your choice. |
| {toml}`run.start`, {toml}`run.end`, {toml}`run.step` | The dates of the run and the length of a period. | Your choice. |
| {toml}`model.thickness`, {toml}`model.K`, {toml}`model.Sy` | The depth, the conductivity and the specific yield of the aquifer. | Change one, run again, and compare. |
| {toml}`model.recharge` | One value per month of the run. | Your choice. |
```

Everything runs offline in a few seconds. {doc}`first-model` goes through this file and its run.

:::::

::::::

A text such as `"30 m"` carries its unit and needs its quotes. A bare number is in SI units.

## Check the file

```bash
hmp check project.toml
```

The check reads the file and computes nothing. When it refuses, the message names the key and what
to write. Change that line and check again, because one message can hide the next one. The check
also finds a DEM file that is missing and an outlet outside the DEM.

## Look at the catchment

For a real catchment, cut it first. It takes a few seconds. Set the mode in the file, then run:

```toml
[run]
mode = "prepare"
until = "site"
```

```bash
hmp run project.toml
```

```text
site        my_catchment, 64.7 km2
```

Compare the area with the one you know. An area near zero means that the outlet is beside the
river. Move the point, or give a larger {toml}`site.snap_window`. With {toml}`figures.report` = `true`,
this run draws the catchment on its DEM and the records of its stations. It keeps the outline and the DEM of the catchment, and
{doc}`/guides/build/cut-a-catchment` says how to write them in files. Then set the mode to
`simulation` and take `until` out.

## Run it

```bash
hmp run project.toml
hmp show first                       # the run, and how it ended
hmp show first water_table_depth     # how deep the water table is
```

The synthetic file names its run `demo`, so write `hmp show demo` for it. The maps are in the
`figures/` folder of the run. {doc}`/results/reading-results` says how to read them.

## Next

- To follow the seasons, give the run a {toml}`run.start`, a {toml}`run.end` and a
  {toml}`run.step`, and the recharge one value per period. {doc}`example-04` does it on a real
  catchment.
- To compare the model with a gauge, declare its record as in
  {doc}`/guides/build/use-your-own-files` and name the station in {toml}`site.gauge`.
- To find K from the mapped streams, follow {doc}`/guides/calibrate/calibrate-k`.
