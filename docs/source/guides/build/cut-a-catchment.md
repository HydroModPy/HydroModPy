# Cut a catchment out of a DEM

In the mode `prepare`, a run stops before the solve and keeps what it made. I use it to get the outline, the streams and
the DEM of a catchment for another program, or to look at the data before I choose a model.

## The shortest file

Three tables are enough: a name, an outlet and a DEM. There is no `[model]`.

```toml
[run]
mode = "prepare"
until = "site"
name = "nancon"

[site]
outlet = [389285.9, 6816518.7]
snap_window = "150 m"
buffer = "10 %"
streams = { threshold = "1 km2" }

[data]
dem = "inputs/dem.tif"
```

```bash
hmp run project.toml
```

The answer gives the area of the catchment in km². {toml}`site.streams` draws the rivers, leave it
out when you do not need them.

## Where it stops

{toml}`run.until` names the last step. Each one adds to the one before.

| `until` | what the run keeps | what the file needs |
|---|---|---|
| `site` | the outline and the box of the catchment, the streams, the DEM cut to the box and its filled copy | `[site]` and the DEM |
| `data` | the records and the grids of `[data]`, over the catchment | the sources of `[data]`, and dates for a dated one |
| `mesh` | the cells | `[mesh]`, unless its defaults suit you |
| `model` | the altitude and the layers of each cell, the parameters | `[model]` |

The default is `data`. A complete project takes the same two lines. Its exports and figures that
need a solve are then left out with a warning. No solver is installed or called.

## Get the files

The run is an ordinary run folder. {toml}`export` writes its layers, its rasters and its tables:

```toml
[[export]]
variable = ["catchment", "stream_network"]
file = "nancon.gpkg"

[[export]]
variable = "terrain/watershed_dem"
file = "dem.tif"

[[export]]
variable = "inputs"
```

`inputs` copies the files the run read, such as a downloaded DEM or a station series, into
`exports/inputs/`, each with the note that gives its source and its licence. A password or a key in
the address of a source is taken out of the note. A file that changed since the run is refused. `hmp export nancon --list` says
all that the run can write, and `deliver_to` sends it to a server, see
{doc}`../share/deliver-exports`.

## Many catchments at once

A `[sites]` table of outlets cuts them all. Give {toml}`site.crs`, the CRS of the coordinates, then

```bash
hmp run project.toml
```

writes one run per outlet, and `campaigns/nancon.gpkg` with every outline and its area in m²,
under `catchment_area`. {doc}`../scale/many-catchments` describes the table.

## Go on to a model

Write `[model]` in the same file, set {toml}`run.mode` to `"simulation"`, take `until` out and run again. The solved run never
takes the folder of the one that stopped, and `hmp show nancon` then opens the solved one. The terrain is not computed twice, since it stays in the
products of the project.
