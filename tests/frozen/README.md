# The frozen formats

A run or a project file of any published format still reads, with the names and units of
today. This folder freezes that promise in two artifacts, and
`tests/architecture/test_frozen_formats.py` refuses to let it go:

- `names.tsv`, one line per name a run or a project file has ever carried (`kind`, `name`,
  `unit`: a field, a series, a table, one of its columns, or a key of the project file). A line
  is never removed. When a name goes away or changes unit, it gets a `[[conversion]]` entry in
  `hydromodpy/changes.toml`, so an older run still reads; the test fails otherwise.
- `format_<FORMAT>.zip` with its `format_<FORMAT>.json`, one small run (the project of
  `tests/small_project.py`) solved once and zipped with the whole folder of the run, beside
  the min, mean and max of a few of its fields and two of its series. The test opens the zip,
  reads the run, exports two products, and compares those numbers to 1e-12.

Regenerate them with:

```bash
python -m tests.frozen.make            # adds the names that are new, writes the run if there is none
python -m tests.frozen.make --again    # writes both again, only before a format is published
```

`FORMAT` in `hydromodpy/store.py` is the single format integer; raise it in the commit that
changes what a run stores, and let `make --again` write the new archive before the format is
published. `test_the_format_of_today_has_its_frozen_run` fails while the archive of the current
format is missing.

This family freezes the shape of a run and the names it carries. The numbers a run gives on a
real catchment are frozen by the other family, `tests/regression/`, whose signatures come from
the v2 and are compared with the tolerances a hydrogeologist would see.
