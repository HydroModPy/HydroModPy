# Share a simulation

`hmp publish` writes a folder, or an archive, that stands alone. It holds the sealed run, the
input files that their licence allows and the metadata that an archive like Zenodo reads.

## Publish a run

```bash
hmp publish runs/nancon_intermittence_mf6 nancon_sim
hmp publish runs/nancon_intermittence_mf6 nancon_sim.tar --archive tar
```

The first argument is one run or several, the last one the folder or the archive to write. Give
the folder of a run, because a name alone means its last version.

```text
nancon_sim/
├── ro-crate-metadata.json   the RO-Crate: every file with its digest and its licence
├── README.md                how to read it, and the inputs left out
├── inputs/                  the files the run read that may travel
└── runs/nancon_intermittence_mf6/   the run
```

A `CITATION.cff` is added when `[study]` names its creators.

An input travels when it has an open licence. The files of a public source have one, and a file
behind `source = "url"` has one when you write {toml}`data.dem.sources.license`. A file of your
own, read with `source = "file"`, has none and is left out. The README of the copy names each
file left out and where to get it. `--no-inputs` leaves all of them out. A run labelled `failed`
is refused, unless you give `--force`.

In the copy, the paths, the host name and the user name of your machine are removed, and the
seal is made again.

`hmp verify` checks every file against its digest, every input of every run against its
provenance, and every seal. It stops with the list of the problems when the folder is not whole:

```bash
hmp verify nancon_sim
```

From Python, `hydromodpy.runs.publish.verify(folder)` gives the same list, empty when the copy is
whole.

## Replay the copy

```bash
hmp replay nancon_sim/runs/nancon_intermittence_mf6
```

The {doc}`replay <../how-to/replay-a-run>` computes the run again beside the copy, as
`<name>_replay`, and says how far the two are. It needs every input in the copy. When one was
left out, the replay is refused (`HMPY.E206`), so a run made from your own files can be read by a
colleague but not replayed from the copy alone. Example 04 is in this case, because it reads
local files.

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
