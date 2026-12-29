---
run: never, its runs need years of data downloaded for real gauges
---

# Many catchments

A model tuned on one catchment runs on a hundred with the same project. The project swaps
`[site]` for a `[sites]` section: a table with one row per catchment, and the cases to play
on each of them. `hmp run` plays one case per site, each in a process of its own, as
`runs/<site>/`. Example 12 of the repository does this on four catchments of Brittany.

```bash
cd examples/projects/12_four_catchments_in_one_project
hmp check project.toml
hmp run project.toml --data-root ~/.cache/hydromodpy-cible            # one run per catchment
hmp run run_calibration.toml --data-root ~/.cache/hydromodpy-cible    # K then Sy on each one
```

`--data-root` sends the downloads to the shared cache of the library
(`~/.cache/hydromodpy-cible/downloads/`). Write {toml}`data.folder` in the project to give the
folder once and drop the option. Without either the data root is the project folder. The second
file holds `base = "project.toml"` and {toml}`run.mode` = `"calibration"`. The modes `simulation`,
`prepare` and `calibration` play every row of the table.

## Declare the sites

The project keeps the model it was tuned with and names no catchment. The table gives the
name, the gauge, the outlet and the calibrated values of each one:

```toml
[sites]
table = "catchments.csv"
parallel = 4

[sites.bind]
place = "study.site"
```

```text
site,place,gauge,x_outlet,y_outlet,model.K,model.Sy
nancon,Le Nançon à Lécousse,J001401001,389285.910,6816518.749,,
flume,La Flume à Pacé,J721401001,344949.0,6797491.0,,
```

- {toml}`sites.table` is a CSV, GeoPackage or Parquet file, read from the project root. Its
  columns are yours, but `run`, `status`, `label`, `error`, `seconds`, `catchment_area` and `missing`
  are written by the campaign in its table of results, so a table that uses one of them is refused.
  The table of results itself reads as the sites table of the next campaign.
- {toml}`sites.bind` renames a column to a dotted key of the project: a column `x_outlet`
  fills {toml}`site.outlet` because the key is `site.outlet`, and `model.K` binds by its
  name. An empty cell leaves the value of the project. The cell is read by the type of the
  key it fills.
- {toml}`sites.include` and {toml}`sites.exclude` choose the rows without editing the table.

### Let Hub'Eau write the table

`[sites.hubeau]` writes the table when its file is not there yet, one row per gauged place of a
rectangle:

```toml
[site]
snap_window = "300 m"
buffer = "10 %"

[sites]
table = "catchments.csv"

[sites.hubeau]
bbox = [300000, 6750000, 400000, 6850000]
crs = "EPSG:2154"
min_years = 15
smallest_area = "10 km2"
largest_area = "500 km2"
```

`hmp run` asks the service and writes `catchments.csv`, and the runs start from it. The file is
the truth from then on. Edit it, drop a row, add a column `model.K`, and nobody writes over it.
Delete it to ask the service again. `hmp check` sends no request unless you add `--inputs`.

{toml}`min_years|sites.hubeau.min_years` counts the days between the opening and the closing of a
gauge. The service does not say here whether the record has gaps, so read the series before you
trust a gauge. The outlet is where the service puts the station, which may be beside the river.
{toml}`site.snap_window`, which an outlet needs with {toml}`site.buffer`, moves it onto the river of the DEM, and a run warns when the area of the
catchment is far from the published one.

In Python, `hmp.sites.from_hubeau({"bbox": [...], "min_years": 15}, crs="EPSG:2154")` gives the
same table as a GeoDataFrame, and its `attrs["left_out"]` says why each other station is not in it.

## Declare the cases

By default the project itself is the only case. `[sites.cases.<name>]` names the variants to
play instead, one run `<site>-<case>` per site and per variant:

```toml
[sites.cases.k2e_5]
set = { "model.K" = "2e-5 m/s" }
```

A case may also lay files over the project with {toml}`base|sites.cases.k2e_5.base`, a list of TOML files. A name is
letters, digits and underscores, because `-` separates the site from the case in the run
name.

`[sites.design]` samples points of parameters instead, one case `<site>-d<k>` per point:

```toml
[sites.design]
method = "lhs"        # lhs, sobol, halton or random
n = 64
seed = 1

[sites.design.parameters."model.K"]
bounds = ["1e-6 m/s", "1e-3 m/s"]
log = true
```

The same seed gives the same points. `design` and `cases` cannot both write the cases.

## Run it and follow it

`hmp run project.toml` plays every case, {toml}`sites.parallel` at once (the CPUs of
the machine when unset), and writes the result after each one: `campaigns/<name>.parquet`
and `.gpkg`, one row per case with its run, its status, its area, its parameters. Figures
written for the campaign land in `campaigns/<name>/`.

```bash
hmp status                       # the runs of the project, one per case
hmp status nancon semnon         # the runs of several projects, one folder each
hmp run project.toml --case 2    # one case only, as a task of a Slurm array
hmp run project.toml --collect   # gather what the cases gave, play nothing
```

A case that failed keeps its folder and is played again on the next `hmp run`; a case
whose process died is `dead` in `hmp status` until it is played again. Each case writes its
own run under `runs/<site>/`, with its figures and exports, and you read it with
`hmp show <site>`.

A calibration on every site is one session: the mode `calibration` fits the parameters
of `[calibration]` on each row of the table, in `sessions/<name>/`, and
{doc}`../calibrate/write-calibration-phases` shows the phases. A parameter has one value per site by
default; {toml}`across|calibration.parameters.K.across` = `"shared"` gives one value to all of them, {toml}`classes|calibration.parameters.K.classes` one per
class of a column of the table.

## Read the results

```python
import hydromodpy as hmp

runs = hmp.runs.find(".")                       # every run of the project
table = hmp.runs.query(".", "SELECT run, status, cells, bytes FROM runs")
one = hmp.runs.open("runs/nancon")
print(one.score(period=("2016-01-01", "2020-12-31")))   # NSE on the scored window
```

`hmp query` asks the tables of every completed run at once, in SQL. Give several folders to
`hmp.runs.find` and `hmp.runs.query`, or to `hmp query` after the request, to read several projects
together. The column `project` of the table `runs` says which one a run comes from. `hmp compare <a> <b>`
says what differs between two runs. {doc}`../calibrate/plan-and-score-experiments` shows how to
score a whole set of runs on any window, without a new solve.

{doc}`cluster` runs the same project on a Slurm cluster.
