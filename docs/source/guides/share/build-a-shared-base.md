# Build a shared base

A base is a folder of unfolded archives. Several people drop their archives in it, and the runs of
all of them are read together: their parameters, their data, their scores and their results.

```text
base/
├── brittany/
│   ├── nancon/      an archive, unfolded
│   └── cheze/
└── vosges/
    └── strengbach/
```

The archives sit one or two folders down. There is no database file and no index to keep up to
date. To add an archive, unfold it there. To remove one, delete its folder.

## Ask the base with HydroModPy

`hmp status`, `hmp query` and `hydromodpy.runs.find` take a base in the place of a project:

```bash
hmp status base
hmp query "SELECT r.site, p.value AS K FROM parameters p JOIN runs r USING (run_id) WHERE p.param_name = 'K'" base
```

Two archives may hold the same run. It keeps its `run_id` everywhere, so a query counts it once.

## Ask it without HydroModPy

`archive.json` describes each run in one flat row: its site, its box in degrees, its area, its period,
its solver, its parameters with their units, its scores and how far to trust it. DuckDB reads all of
them at once:

```sql
SELECT a.study.title, r.name, r.site, r.label, p.param_name, p.value, p.unit
FROM read_json('base/**/archive.json', union_by_name = true) a,
     unnest(a.runs) AS t(r),
     unnest(r.parameters) AS u(p)
WHERE a.open;
```

The trials of the calibrations give a score for each set of parameters that was tried, the poor ones
included:

```sql
SELECT filename, trial, "values", cost
FROM read_json('base/**/sessions/*/trials.jsonl', union_by_name = true, filename = true);
```

The tables under `runs/<name>/tables/` are Parquet files and the fields are Zarr stores. For a base
of many runs, make one table of the rows with `COPY (...) TO 'runs.parquet'` and make it again when
the base changes. The archives stay the only source.

## For a program that learns from it

A program, or a language model, needs to know what each number is without this documentation.

- `dictionary.json` gives the unit and the meaning of each field, column and option.
- `provenance.json` of a run gives under `options` the value of every option that moves a number, the
  defaults too, because another version may have other ones. A run made before this was added has
  `options_recorded` at false.
- `label` separates a run that was only tried from one that was calibrated, then evaluated on other days.
- `open`, `license` of the study and `license` of each input say what may be used, and how.
- `sha256` names a file by its content. Two archives with the same DEM have the same digest, so a base
  that wants to save room keeps the file once.

## Receive archives from other people

Check an archive before you put it in the base:

```bash
hmp verify received.zip
```

An archive that would write outside its folder, holds a link or unfolds to more than the disk has left
is refused. A file able to run code when it is opened is named. A digest says that a file did not change since the archive was made. It
does not say who made it, and `[study] creators` is what the author wrote.

`id` in `archive.json` is the digest of `files.sha256`, the list of the files with their own digests. It
comes from the content alone, so the same archive received twice has the same `id`.
A light archive (`--no-fields`) is often enough for a base. The one of example 04 weighs 4 MB in the
place of 25 MB.

## What stays readable

The layout of an archive has its own number, `version` in `archive.json`, and the runs have theirs. A
newer HydroModPy reads the older ones. A key it does not know is ignored, so a program that reads
`archive.json` should do the same.
