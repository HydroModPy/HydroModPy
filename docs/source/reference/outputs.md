# Outputs of a run

A run is the folder `runs/<name>/` of the project. A completed run with the same solution is given
back without solving again, unless `--force` (`force=True` in a script). A new solve under a taken
name goes to `<name>_v2`, so nothing is overwritten.

| Entry | What it holds |
|---|---|
| `README.md` | What is in the folder and how to read it |
| `config.toml` | The project that was run, each option with the file it comes from |
| `logs/run.log` | The steps with their dates, the warnings and the error, see {doc}`/guides/scale/follow-a-run` |
| `outcome.json` | `running`, `completed`, `failed` or `stopped`, and the error of a failed run |
| `provenance.json` | Versions, the digest and licence of each input, the solver binaries |
| `manifest.json` | The seal, one digest per file and per array. A folder that has it never changes |
| `fields.zarr` | The fields on the mesh, with the mesh (UGRID, CF) |
| `final_state.zarr` | The last state in full precision, to start another run |
| `tables/` | Budgets, series, parameters and networks, one Parquet file each |
| `profile.parquet` | The time of each step |
| `figures/`, `exports/`, `report/` | What is drawn or written from the run. They stay outside the seal, and `logs/` too |

{toml}`run.precision` sets the precision of the fields, {toml}`run.fields` which of them are kept,
and {toml}`run.keep_solver_files` whether the files of the solver stay. In a script,
`hmp.runs.open(path)` gives a {class}`~hydromodpy.Run`.

## Fields

A run holds the fields its solver and its options produce.

```{hmp-registry} FIELDS
```

## Tables

```{hmp-registry} TABLES
```

## Export formats

A request of {toml}`export` or of `hmp export` names a variable, and a format or a file suffix.

```{hmp-registry} EXPORTS
```
