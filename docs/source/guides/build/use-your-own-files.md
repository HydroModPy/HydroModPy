# Use your own files

A source of `[data]` can read a public service or a file on disk. When I bring my own data, I put
the files in the project, in `inputs/` for instance, and declare them with `source = "file"`.
Units are converted to SI when the file is read.
What HydroModPy downloads goes in `downloads/`, one folder per variable, so `inputs/` holds only my files.

## Where a path is read

A relative path is read from the folder of the file that writes it, so a project can move or be
shared with its `inputs/`. An absolute path is read as it is. A path that starts with `data:` is
read under the data folder, which is the project folder by default. Use it for files that several
projects share.

```toml
[data]
dem = { sources = [{ source = "file", path = "inputs/dem.tif" }] }
```

## One data folder for several projects

Write the folder once, in {toml}`data.folder` of each project. A relative folder is read from the
project file, and `~` is your home.

```text
hydro/
├── shared/     the files you share, and downloads/ for what is fetched
├── nancon/     project.toml, runs/
└── canut/      project.toml, runs/
```

```toml
[data]
folder = "../shared"
dem = "bdalti"                                                       # downloaded once
hydrography = { sources = [{ source = "file", path = "data:streams.gpkg" }] }  # shared/streams.gpkg
```

What one project downloaded, the others read without the network. `--data-root` on the command line
wins over the key, for one command. The folder changes no number, so a run already there is given
back when only the folder moved. A project that you send to someone needs this folder too.

The digest of each file that a run reads goes into its `provenance.json`.

## Station series

A series of stations is a table with a `datetime` and a `value` column, in CSV or Parquet. Each
station also needs a place and a unit. With a few stations I write them in the project, in
{toml}`data.groundwater_level.sources.locations`, and no other file is needed.

```toml
[data.groundwater_level]
path = "inputs/my_piezometer.csv"
locations = { id = "F4", x = 363780.7, y = 6897112.7, crs = "EPSG:2154", unit = "m" }
```

With several series, `path` is their folder and `locations` a list. The station `F4` reads
`F4.csv` or `F4.parquet`, unless its `file` gives another name. The `crs` and the `unit` that all
stations share are written once, on the source.

```toml
[data.groundwater_level]
path = "inputs/piezometers"
crs = "EPSG:2154"
unit = "m"
locations = [
  { id = "F4", x = 363780.7, y = 6897112.7 },
  { id = "P5", x = 363900.0, y = 6897200.0, file = "borehole_2016.csv" },
]
```

### Many stations

For a network, the same columns go in a location file beside the series, and `locations` is left
out. The file is `<variable>_file_LOC.csv`, or any single `*_LOC.csv` of the folder. The columns
`crs`, `unit` and `file` are optional. Shapefile, GeoPackage and GeoJSON also work.

```text
id,x,y,crs,unit
NANCON,389285.9,6816518.7,EPSG:2154,m3/s
```

```toml
[data.discharge]
sources = [{ source = "file", path = "inputs/discharge", stations = ["NANCON"] }]
```

The name `discharge_file_NANCON_D.csv`, with the step and optionally the first and last dates,
also works and is read before `NANCON.csv`. When a folder holds two series of one station, the run
stops and lists them. Point `path` at the one to read.

All the stations can also sit in one table, with a column that names the station of each row.

```toml
[data.groundwater_level]
path = "inputs/all_piezometers.parquet"
station_column = "code_bss"
locations = [
  { id = "F4", x = 363780.7, y = 6897112.7, crs = "EPSG:2154", unit = "m" },
  { id = "P5", x = 363900.0, y = 6897200.0, crs = "EPSG:2154", unit = "m" },
]
```

A series of the whole catchment, such as the discharge, reads the station named by
{toml}`site.gauge`.

### How a CSV is read

The columns are separated by commas, semicolons or tabs, and the decimal mark is a point or a
comma, so a file saved by a French spreadsheet is read as it is. Dates are written `2016-02-13` or
`13/02/2016`. When no row says which number is the day, as in a series of the first of each month,
the run stops and asks for `date_format`. A text that is no number stops it too, and so does
`-9999` until `nodata` says that it marks a missing value. An empty value is a gap.

```toml
[data.groundwater_level]
path = "inputs/my_piezometer.csv"
date_column = "Date"
value_column = "Niveau"
date_format = "%d/%m/%Y"
nodata = -9999
locations = { id = "F4", x = 363780.7, y = 6897112.7, crs = "EPSG:2154", unit = "m" }
```

`hmp explain data.groundwater_level.sources` lists the other keys.

## A file behind a URL

`source = "url"` reads one file on a server. It applies to the data read from a single file, such
as a DEM, a geology map or a stream network.

```toml
[data]
dem = { sources = [{ source = "url", url = "https://example.org/dem.tif", sha256 = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef", license = "CC-BY-4.0" }] }
```

The address may be the one of a map service. A WCS answers from an address with no `.tif`, so the
format is the one its answer names. A service that answers with an error message instead of a file
is refused, and the message is shown.

```toml
[data]
dem = { sources = [{ source = "url", url = "https://example.org/wcs?service=WCS&version=2.0.1&request=GetCoverage&coverageId=dem_25m&format=image/tiff&subset=E(380000,400000)&subset=N(6800000,6830000)" }] }
```

The file is downloaded into the data cache and read from there afterwards. HTTPS is accepted as
it is. Plain HTTP needs the `sha256` of the file. Give a `license` if you want
{doc}`hmp publish <../share/share-a-simulation>` to copy the file.

## Check what was read

The mode `prepare` ({toml}`run.mode`) loads the sources and stops before the mesh, so a wrong path
or column shows in a few seconds. The run keeps the records it read, and {toml}`figures.report` = `true`
draws them.
