# Concepts

Six words name the things on disk. This page is the whole mental model you need before
{doc}`example-04`.

```text
demo/                                a project: a folder with a project.toml
├── project.toml                     marks the root; every relative path is read from it
├── inputs/                          your own files, under any name you like
├── downloads/                       what the data sources fetched, one folder per variable
├── runs/
│   ├── demo/                        a run, see below
│   └── demo_v2/                     the next run of the same name
├── sessions/                        one folder per calibration, sessions/<name>/
├── campaigns/                       the results of a [sites] project
├── trash/                           the runs you put away, until you empty it
└── .hmp/                            work folders and locks, disposable
```

**Project.** A folder that holds a `project.toml`. `hmp init` writes one to start from, and
`hmp init --example <name>` copies one of the examples into it. The TOML file holds the
arguments of the functions a script calls, one section per options class: {toml}`run`,
{toml}`site`, {toml}`data`, {toml}`mesh`, {toml}`model`, {toml}`solver`, {toml}`transport`,
{toml}`calibration`, {toml}`figures`, {toml}`export`, {toml}`sites`, {toml}`study`. A bare
number in the file is SI (metres, seconds, m/s, m3/s); a string with a unit, such as
`"30 m"` or `"0.8 mm/day"`, is converted on the way in.

**Site.** The catchment a file models, declared in `[site]`. A real catchment names itself
with {toml}`site.name`, gives its outlet with {toml}`site.outlet` and its gauge with
{toml}`site.gauge`; the observed series and the scores read that station unless a section
names another. A synthetic site is built without a DEM, with {toml}`site.synthetic`.

**Run.** One execution of one project, in `runs/<name>/`, where {toml}`run.name` gives the
name. The folder holds the resolved project (`config.toml`), the fields (`fields.zarr`), the
last state (`final_state.zarr`), the tables (`tables/*.parquet`), the figures, the exports
if there are any, the profile, the provenance, the outcome, a `README.md` and, written last, the seal
(`manifest.json`). The sealed files of a completed run never change. Running the same project
again gives the same run back; a changed project takes the next version of the name. A failed run keeps its
folder and `--resume` continues it there. A command that takes a run takes its folder,
`runs/demo`, or its name, and a name alone means the last version. {doc}`first-model` lists
the files one by one.

**Session.** One calibration, in `sessions/<name>/`: `session.json` (the state, the phases,
the values found), `trials.jsonl` (one line per trial), `series/` (the simulated values of
each trial), `found/<phase>.toml` (the values a phase found, as a project to lay over the
file) and `report.md`. `hmp promote` makes a run of one trial, which you read like any
other run. {doc}`../guides/calibrate/calibrate-k` walks through one.

**Mode.** What `hmp run` does with a project file, written in {toml}`run.mode`. It is `simulation`,
`calibration`, `prepare` or `spinup`. The file says it, so the same file gives the same
work next year. In a script, `hmp.run(project)` follows it too.

**Campaign.** A `[sites]` project played on every row of its table: `hmp run` plays one
case per site as `runs/<site>/` and writes `campaigns/<name>.parquet`, one row per case.
{doc}`../guides/scale/many-catchments` walks through one.

**Trash.** `hmp trash <run>` moves a run to `trash/`; `hmp trash --restore <name>` takes it
back, `hmp trash --empty` deletes what it holds. A later run may take the name of a trashed
one, and then the trashed run cannot come back under it.

## Reading a TOML file

- Each section is a request: what to model, when, where, what to draw and write at the end.
  `hmp config project.toml` prints the file with the origin of each key, and `hmp schema`
  gives its JSON schema for an editor.
- A file may name files to lay over it, and the command line adds `--overlay <file>` and
  `--set key.path=value`, both repeatable. The last one wins.
- {doc}`The parameter reference <../reference/parameters/index>` has one card per key,
  generated from the options classes the code reads.

Next: {doc}`first-model` for the first run, or {doc}`example-04` if you have already run the
starter.
