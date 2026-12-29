# Share a simulation

`hmp publish` writes an archive: runs, their parameters, their data and what they gave, in one
folder or one file that stands alone. Unfolded on another machine, it is a project folder like any
other. It reads, compares and plays again there.

## Write an archive

```bash
hmp publish project.toml nancon.zip
hmp publish runs/nancon_intermittence_mf6 one-run.zip
hmp publish project.toml runs/nancon_intermittence_mf6 both.zip
```

The last argument is the file to write, or a folder when it does not end with `.zip` or `.tar`.
A project file with nothing beside it brings all its completed runs and all its calibrations. A
run brings the runs it starts from. The folder of a calibration, `sessions/<name>`, brings the runs
it kept. One archive holds one project.

```text
nancon/
├── archive.json             one row per run, calibration and input
├── files.sha256             the digest of each file, for `sha256sum -c files.sha256`
├── dictionary.json          the unit and the meaning of each field, column and option
├── ro-crate-metadata.json   the same content for the tools that read an RO-Crate
├── README.md, CITATION.cff
├── project.toml             the project, with its other files at their own place
├── inputs/                  the files that sat outside the project folder
├── runs/<name>/             the runs
└── sessions/<name>/         the calibrations, with every trial, the poor ones too
```

A file of the project keeps its place, so a run that names nothing outside is copied to the byte,
with its seal. A file from elsewhere, such as `../../data/dem.tif`, goes under `inputs/` and the
project files of the archive name it there. The run then gets a new seal, and its row in
`archive.json` keeps the digest of the first one.

The names of your machine, your e-mail and the secrets are taken out of what HydroModPy wrote. A
file of yours is not changed. When a path of the machine, a password or a key is found in one,
nothing is written and the command says where it is. This search knows the usual forms and no
others, so look at what you attach.

## Say what may be shared

`[study]` says who made the study and under which licence, and it gives a licence to your own
files. The files of a public source already have theirs.

```toml
[study]
title = "Summer drying of the upper Nançon"
creators = ["Riviere, Ada"]
license = "CC-BY-4.0"
input_licenses = { "data/*" = "etalab-2.0", "data/private_wells.csv" = "LicenseRef-private" }
attached = ["analysis.py", "README.md"]
```

The key of `input_licenses` is a path or a pattern read from the project folder, `"*"` names every
file of yours, and the last pattern that matches wins. Write a licence by its
[SPDX name](https://spdx.org/licenses/), such as `CC-BY-4.0`, `etalab-2.0` or `ODbL-1.0`. A file
whose licence is missing, unknown or private (`LicenseRef-...`) is left out, and the archive says its
name, its digest and where to get it. `attached` adds other files of the project folder, a script for
example. A change of `[study]` does not ask for a new run.

The command ends with two answers, which `archive.json` keeps.

- `open`: anyone may share this archive. It needs a licence and an author in `[study]`, and no file
  whose licence forbids it.
- `whole`: every run in it can be computed again from the archive alone.

When one of them is false, the reasons follow. Three options change what goes in:

| Option | Effect |
|---|---|
| `--all-inputs` | Takes every input, for a colleague or a backup. The archive says it is not open. |
| `--no-inputs` | Takes none of them. |
| `--no-fields` | Leaves out the fields that change in time. The mesh, the properties, the tables and the last state stay, and `hmp replay` gives the fields back. |

A run that never completed is refused by name and left out of a project. `--force` takes it, which
is useful for a base that also learns from what failed.

## Check and use an archive

```bash
hmp verify nancon.zip
unzip nancon.zip
hmp status nancon
hmp replay nancon/runs/nancon_intermittence_mf6
```

`hmp verify` checks each file against its digest, each seal, the runs that others start from, and
what `archive.json` says of the runs and of the licences. A file that was added is named, so check an
archive before you run something in its folder. The command stops with the list of the problems. It
runs nothing of the archive and opens no script. An archive may hold a Python script of its author, so
read it before you run it.

{doc}`replay-a-run` says what a replay does and when it is refused. {doc}`build-a-shared-base` puts
many archives together.

## What a run folder says of you

A run folder records the host name, the user name and the paths of the machine it ran on. Before
you share one by hand:

```bash
hmp privacy runs/nancon_intermittence_mf6           # one line per path, host, name or secret
hmp privacy runs/nancon_intermittence_mf6 --clean   # also remove what the list names
```

`--clean` changes files of the run, so make a copy of the folder first if you want the run itself.

## Pin the inputs of a project

`hmp lock project.toml` writes `hydromodpy.lock` beside the project, with the digest of each
input. A run with `--frozen` reads only what the lock pins and refuses anything else:

```bash
hmp lock project.toml
hmp run project.toml --frozen
```

`hmp lock project.toml --check` asks whether the files still match the lock, without a run. It
writes nothing, lists what differs and exits with an error when something does.
