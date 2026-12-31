# Add a data source

A data source is a function from a request to a `Loaded`. The request holds the box, the
dates and the data folder of the variable, and the wrapper `@source` around the function
checks them, answers from the cache and records where the data come from.

The example adds a sea level that rises at a constant rate, to
`hydromodpy/data/oceanic.py`.

## Three steps

1. Open a section `# %% source: rising` before the registry, and write the options of the source
   there. `source` is the word a project writes to pick it.

   ```text
   class SeaLevelRising(Options):
       """A sea level that rises at a constant rate over the run."""

       source: Literal["rising"] = "rising"
       value: Length = Field(description="Mean sea level on the first day of the run, in m.")
       rise_per_year: Length = Field(description="Rise of the level in one year, in m.")
   ```

2. Write the function. The values are in SI units inside the tree.

   ```text
   @source("sea_level", "rising", kind="files", period="required")
   def sea_level_rising(spec: SeaLevelRising, request: Request, call: Call) -> Loaded:
       """The level of the first day plus the rise, on every day of the run."""
       import pandas as pd

       days = pd.date_range(start=request.start, end=request.end, freq="D")
       years = np.arange(len(days)) / 365.25
       record = Record(
           stamps=days.to_numpy().astype("datetime64[s]"),
           values=float(spec.value) + float(spec.rise_per_year) * years,
           unit=INTERNAL_UNIT["sea_level"],
           source="rising",
           variable="sea_level",
       )
       return Loaded("sea_level", records=(record,))
   ```

3. At the end of the file, add the line `"sea_level_rising": sea_level_rising` to `SOURCES`,
   and add `SeaLevelRising` to the union of `SeaLevelData`. The key of `SOURCES` is the
   variable and the source, `<variable>_<source>`.

A project then reads it like any other source:

```toml other-file
[run]
name = "coast"
start = 2001-01-01
end = 2001-12-31
step = "1 month"

[site]
crs = "EPSG:2154"
synthetic = { size = [1000, 1000], cells = [10, 10], shape = "linear", base_elevation = 0, right_to_left_amplitude = 5 }

[data.sea_level]
sources = [{ source = "rising", value = 1.0, rise_per_year = "50 mm" }]

[model]
thickness = "30 m"
K = "1e-4 m/s"
Sy = 0.05
drain = true
recharge = "0.8 mm/day"
boundaries = { ocean = { level = "mean" } }
```

The run keeps the daily values in its table `records`. `level = "mean"` holds the sea at the
mean of the record, 1.025 m here, for the whole run. With `level = "record"` the sea follows
the record, one mean per period, and a steady period takes the mean of the whole record.

A source that downloads names its host in `@source(..., hosts=...)`, so a call that is offline
or bounded refuses it, and its `license` goes in the sidecar of what it fetches. A file of the
user is read by a `FileOptions` class, which resolves the path inside the roots of the call.

`tests/ports/test_data_source.py` checks that every key of `SOURCES` belongs to a section and
that every section refuses an unknown key.

## From another package

A package can bring a source without a change to HydroModPy. It writes the same options class and
the same function, gives the function its class, and declares it as an entry point.

```text
sea_level_rising.options = SeaLevelRising
```

```toml other-file
[project.entry-points."hydromodpy.data.source"]
sea_level_rising = "my_package.sea:sea_level_rising"
```

The name of the entry point is `<variable>_<source>`, and `<source>` is the one word the
`source` field of the class takes. A project then writes `source = "rising"` in
`[data.sea_level]`, and the class reads its keys like those of any source. A plugin source with no
options class, or with another name, warns and cannot be named.
