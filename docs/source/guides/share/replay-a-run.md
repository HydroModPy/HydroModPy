# Replay a run

A replay computes a completed run again from what its folder keeps and says how far the two are.
I use it to check that a kept run can still be done, to read a run that a colleague published,
and to bring back fields that `hmp purge` deleted. The run it reads is never rewritten.

```bash
hmp init demo && cd demo
hmp run project.toml
hmp replay runs/demo
```

```text
run          /home/you/demo/runs/demo_replay
largest_gap  {'head': 0.0, 'water_table_altitude': 0.0, ...}
```

The new run is `runs/<name>_replay`. `largest_gap` is, for each field both runs store, the largest
absolute difference in the unit of the field. It is `inf` when a cell has a value in one run only.
With `--strict` the command fails (`HMPY.E504`) as soon as one gap is above zero, and the new run
stays on disk to look at.

## What it reads

The replay reads `config.toml` of the run, the arrays a script changed (`edits.zarr`), the values
a function set ({doc}`../build/change-a-forcing-during-a-run`) and the list of inputs in `provenance.json`
with the digest of each. It writes no export and draws no figure.

A window of a long run is replayed from the window before it, which must still be in the project.
A run that started from another run needs that run too, under the same seal.

## When it is refused

- An input is gone or its bytes changed (`HMPY.E206`). The message names the files. Put the
  original file back.
- A run that the replay starts from was replaced by another one (`HMPY.E504`).
- A script changed the model in a way no array holds, for instance by adding a well. The run says
  so in `replayable` of its `provenance.json` (`HMPY.E504`).
- The run is not completed (`HMPY.E800`).

A new version of HydroModPy or another solver binary does not refuse a replay. Read the gaps. The
`provenance.json` of each run says which version and which binaries made it.

An archive is unfolded and replayed the same way, `hmp replay <archive>/runs/<name>`, and the new run
is written beside the one of the archive. It needs every input, which `whole` in `archive.json`
says. A file of your own goes in when you give it a licence, or with `--all-inputs`
({doc}`share-a-simulation`). Example 04 reads local files without a licence, so it needs one of the two.
