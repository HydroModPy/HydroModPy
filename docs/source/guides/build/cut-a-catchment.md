# Cut a catchment out of a DEM

In the mode `prepare`, a run stops before the solve and keeps what it made. I use it to get the outline, the streams and
the DEM of a catchment for another program, or to look at the data before I choose a model.

## The shortest file

```bash
hmp init mine --start catchment
```

writes this `mine/project.toml`. There is no `[model]`.

```{hmp-starter} catchment
```

Change the outlet, then

```bash
hmp run mine
```

The answer gives the area of the catchment in km². The outline and the streams are in
`mine/runs/catchment/exports/catchment.gpkg`, and the DEM cut to the catchment is in `dem.tif`
beside it. {toml}`site.streams` draws the rivers, leave it out when you do not need them.

## Where it stops

{toml}`run.until` names the last step. Each one adds to the one before.

| `until` | what the run keeps | what the file needs |
|---|---|---|
| `site` | the outline and the box of the catchment, the streams, the DEM cut to the catchment and its filled copy | `[site]` and the DEM |
| `data` | the records and the grids of `[data]`, over the catchment | the sources of `[data]`, and dates for a dated one |
| `mesh` | the cells | `[mesh]`, unless its defaults suit you |
| `model` | the altitude and the layers of each cell, the parameters | `[model]` |

The default is `data`. A complete project takes the same two lines. Its exports and figures that
need a solve are then left out with a warning. No solver is installed or called.

## Get other files

The run is an ordinary run folder. {toml}`export` writes its layers, its rasters and its tables. One
more table copies what the run read:

```toml
[[export]]
variable = "inputs"
```

`inputs` copies the files the run read, such as a downloaded DEM or a station series, into
`exports/inputs/`, each with the note that gives its source and its licence. A password or a key in
the address of a source is taken out of the note. A file that changed since the run is refused. `hmp export catchment --list` says
all that the run can write, and `deliver_to` sends it to a server, see
{doc}`../share/deliver-exports`.

## Load data only

A rectangle takes the place of the outlet, and then the DEM may be left out:

```toml
[run]
mode = "prepare"
until = "data"
name = "around_the_nancon"

[site]
crs = "EPSG:2154"
bbox = [385000, 6815000, 392000, 6822000]

[data]
hydrography = "bdtopage"

[[export]]
variable = "inputs"
```

A dated source, such as a discharge or a recharge, also needs {toml}`run.start` and {toml}`run.end`.
With a DEM in `[data]`, the same rectangle is cut out of it.

## Look at the site

```toml
[figures]
report = true
```

writes `figures/report.html` in the run: the maps, the numbers of the catchment, the climate, the
records and the list of the stations. Each figure is also a file of its own beside the page. A source
that does not answer is named on the page and does not stop the others, unless
{toml}`run.refused_data` is `"raise"`.

## Many catchments at once

A `[sites]` table of outlets cuts them all. Give {toml}`site.crs`, the CRS of the coordinates, then

```bash
hmp run project.toml
```

writes one run per outlet, and `campaigns/catchment.gpkg` with every outline and its area in m²,
under `catchment_area`. {doc}`../scale/many-catchments` describes the table.

## Go on to a model

Write `[model]` in the same file, set {toml}`run.mode` to `"simulation"`, take `until` out and run again. The solved run never
takes the folder of the one that stopped, and `hmp show catchment` then opens the solved one. The terrain is not computed twice, since it stays in the
products of the project.
