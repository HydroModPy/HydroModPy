# Use your own files

A source of `[data]` can read a public service or a file on disk. When I bring my own data, I put
the files in the project, in `inputs/` for instance, and declare them with `source = "file"`.
Units are converted to SI when the file is read.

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
├── shared/     the files you share, and data/ for the downloads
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

A series of stations is a CSV with a `datetime` and a `value` column, and a location file beside
it that says where each station is and in which unit its values are. The location file is
`<variable>_file_LOC.csv` or `<variable>_custom_LOC.csv`, with the columns `id`, `x`, `y`,
`crs` and `unit`. Shapefile, GeoPackage and GeoJSON also work.

```text
id,x,y,crs,unit
NANCON,389285.9,6816518.7,EPSG:2154,m3/s
```

```text
datetime,value
2000-01-31,2.47
2000-02-29,1.27
```

The source names one file, or the folder that holds the series of several stations.

```toml
[data.discharge]
sources = [{ source = "file", path = "inputs/discharge", stations = ["NANCON"] }]
```

In a folder, the series of a station is named after the location file and the station, such as
`discharge_file_NANCON_D.csv`, with the step and optionally the first and last dates. When a
folder holds two series of one station, the run stops and lists them. Point `path` at the one to
read. A series of the whole catchment, such as
the discharge, reads the station named by {toml}`site.gauge`. `hmp explain data.discharge.sources`
lists the other keys, such as the names of your columns.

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

`hmp run project.toml --until data` loads the sources and stops before the mesh, so a wrong path
or column shows in a few seconds. The run keeps the records it read. `hmp overview project.toml`
draws what was loaded.
