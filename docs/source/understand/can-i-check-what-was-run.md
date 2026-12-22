# Can I check what was run?

Yes. A run is a folder that keeps what produced it, and it can be read without the person who
made it. This record is its {term}`provenance`.

## What the folder keeps

| File | What it says |
|---|---|
| `config.toml` | The project that ran, with the file each option comes from. |
| `provenance.json` | The version of HydroModPy and of the numeric packages, the digest and licence of each input, the digest of each solver binary. |
| `manifest.json` | The seal, written last. It holds a digest of every file of the run. |
| `outcome.json` | How the run ended, and its error when it failed. |
| `README.md` | A short description of the folder. |
| `fields.zarr`, `tables/` | The results. |
| `final_state.zarr` | The last state at full precision, to start another run. |

A folder without `manifest.json` is a run that never completed. A digest is a short code computed
from the content of a file. If one byte changes, the code changes. In Python,
`hmp.runs.open(folder).problems()` returns one sentence per file that changed after the seal, and
an empty list when the run is intact.

## What makes two runs the same

Each run has a solution key, computed from everything that moves a number. It includes the options
of the site, data, mesh, model, solver, transports and time, the content of every input file, the
installed code of HydroModPy and its plugins, the numeric packages, the solver binaries, the runs
it starts from and the arrays a script changed. The name of the run, its figures and its exports
are not in it. A run with a key that exists is not computed again, unless you pass `--force`.

## What you can ask

| You want to know | Command |
|---|---|
| What one run is | `hmp show <run>`, and `hmp show <run> config` for its project |
| What differs between runs | `hmp compare <run A> <run B>`, with `--field head` for the difference of a field |
| Whether the result can be computed again | `hmp replay <run>` |
| Which data a project reads | `hmp lock project.toml`, then `hmp run project.toml --frozen` |
| What a folder says about your machine | `hmp privacy <run>` |
| How to hand a run over | `hmp publish <run> <folder>` |

`hmp replay` checks that each input still has its digest, computes the run again in a new run named
`<name>_replay`, and prints the largest gap of each field with the first one
({doc}`/how-to/replay-a-run`).

`hmp lock` writes `hydromodpy.lock` at the root of the project with the digest, the licence and the
size of each cached file and of each file of yours. A run with `--frozen` reads only what the lock
pins. `hmp lock --check` lists what has changed since, and writes nothing.

## Handing a run to someone

`hmp publish` copies the sealed run, writes its RO-Crate metadata and removes the names of your
machine. It refuses a run whose seal is broken. It copies an input file only when its licence is
known, which is the case for the public sources and for a URL source that states one
({toml}`data.hydrography.sources.license`). A local file of yours has no licence, so it is left out, and the
copy says where it came from. Send such a file yourself. `--no-inputs` leaves every input out, and
`--archive tar` or `zip` writes one file. To check a copy you received, call
`hmp verify <folder>`, which stops with the list of its problems. More on
this in {doc}`/get-started/share-a-simulation`.

## What this does not prove

A record shows what was run. It does not show that the run was a good idea. Two identical records
mean two identical computations, and a correct computation can still rest on a poor assumption or a
poor dataset ({doc}`what-validated-means`, {doc}`where-the-data-come-from`).
