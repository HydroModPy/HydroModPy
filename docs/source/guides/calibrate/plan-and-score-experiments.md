---
run: [plan, example-04-run]
---

# Plan experiments and score them later

A plan of experiments runs one model at many points of a box of parameters. You draw the points
once, play them once, then score the stored runs as many times as you want without a new solve.

## Draw the points

A project with a `[sites]` section can draw its own cases. Here the sites table has one row, and
`[sites.design]` draws eight pairs of K and Sy for it. Start from the starter, play it once
before you add anything, then write the table:

```bash
hmp init plan && cd plan
hmp run project.toml                 # runs/demo, with K = 1e-4 m/s
printf 'site\ndemo\n' > sites.csv
```

```toml
[sites]
table = "sites.csv"

[sites.design]
method = "sobol"
n = 8
seed = 1

[sites.design.parameters."model.K"]
bounds = ["1e-6 m/s", "1e-3 m/s"]
log = true

[sites.design.parameters."model.Sy"]
bounds = [0.01, 0.3]
log = true
```

Append these lines to `project.toml`, then:

```bash
hmp check project.toml
hmp campaign project.toml
```

Each point is a case, a run `runs/demo-d0` to `runs/demo-d7`. The same {toml}`sites.design.seed`
gives the same points, and a case that is done is not solved again. Set
{toml}`sites.design.method` to `lhs`, `sobol`, `halton` or `random`. Write `log = true` for a
parameter that spans several decades, otherwise almost every point falls in the top one.
Change the model, not the plan, and every case is played again. The parameters and the values
drawn are columns of `campaigns/demo.parquet`.

## Score the runs

`run.score` pairs a series of the run with what was measured and gives one number. The measure
is the record the run keeps, loaded by `[data.discharge]` for a gauge, or a series that you give
as `observed`. The starter has no gauge, so this script uses the first run, `runs/demo`, as the
measure.

```python
import hydromodpy as hmp
import pandas as pd

observed = hmp.runs.open("runs/demo").series("discharge")

table = pd.read_parquet("campaigns/demo.parquet")
windows = {"all": ("2001-01-01", "2001-12-31"), "summer": ("2001-06-01", "2001-09-30")}
for name, period in windows.items():
    table[f"nse_{name}"] = [
        hmp.runs.open(f"runs/{run}").score(observed=observed, period=period)
        for run in table["run"]
    ]
print(table[["run", "model.K", "model.Sy", "nse_all", "nse_summer"]].to_string(index=False))

figure = hmp.figures.parameter_space(table, "model.K", "model.Sy", "nse_all")
figure.savefig("parameter_space.png", dpi=150)
```

`period` holds two days, both included. {toml}`calibration` scores its trials with the same
functions, so the number of a run is the one a calibration would give it. `metric` takes a name
of the metrics or your own function of the simulated and the observed values, see
{doc}`../../contribute/add-a-metric`. To score a head, give `variable="head"` and a `station`.

The figure `parameter_space` draws each row of the table as a point on the two parameters,
coloured by one column. A ring marks a row with no score.

## Score the stream network

A network metric compares the cells that flow with a mapped network. A run that loaded
`[data.hydrography]` keeps the mapped lines, so it can be scored later:

```python
from hydromodpy.runs.network import score_network

run = hmp.runs.open("runs/nancon_intermittence_mf6")
print(score_network(run, metric="distance_gap", period=("2001-01-01", "2002-12-31")))
```

Run this in the folder of {doc}`example 04 <../../start/example-04>`. `metric` is
`distance_gap` or `distance_mean`, in metres. The fields are stored in 32 bits by default, so a
cell right at the seepage threshold can differ from the calibration. Set
{toml}`run.precision` = `"exact"` if that matters.

## Ask every run at once

`hmp query` runs SQL over the tables of all completed runs:

```bash
hmp query "SELECT r.run, b.term, avg(b.flux_out) AS mean_out FROM budgets b JOIN runs r USING (run_id) GROUP BY r.run, b.term"
```
