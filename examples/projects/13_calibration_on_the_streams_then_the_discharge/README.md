# Example 13: K on the mapped streams, then Sy on the discharge

The Nançon catchment (Ille-et-Vilaine, 65 km2) on cells of 150 m. Its hydraulic conductivity is
fitted on its mapped streams, then its specific yield on its gauged discharge. Nothing in the
library plays this sequence for you: `project.toml` writes it, and it is yours to change.

In a steady state, how far up the valleys the streams reach depends on K / R, the conductivity over
the recharge. The recharge is known, so the mapped streams give K, and the storage plays no part.
The storage shapes how the discharge falls between two winters, so the gauge gives Sy once K is
fixed. Fitting both on the discharge alone leaves pairs of K and Sy that do as well as each other.

## Commands

From this folder:

```bash
hmp check project.toml                     # what each phase looks for, nothing is solved
hmp run project.toml                       # the calibration, a few minutes
hmp promote nancon_calibration 3 --phase storage   # keep another trial as a run
```

## What comes out

`sessions/nancon_calibration/` holds the session. `report.md` says in words what was found, how
sure it is and which parameters were not fitted. `trials.jsonl` has one line per trial,
`session.json` the same facts for a program, `series/` the simulated series, and `found/` the
values of each phase as a TOML that goes over the project. The best trial is kept as a run under
`runs/`.

On this catchment K comes out near 9e-5 m/s, with an interval of almost one order of magnitude: the
streams of the map are placed to about 300 m on cells of this size. Sy comes out near 0.03. The
interval of Sy holds K fixed, so it is narrower than what is really known.

## From Python

- `py1_play_the_project.py` plays `project.toml` and reads the session.
- `py2_one_search_per_phase.py` writes the two phases as an ordinary loop, with one
  `calibration.search` per phase on a cost written in the script.
- `py3_ask_and_tell.py` plays the trials by hand, one `ask` and one `tell` at a time.

## Change it

A phase takes other parameters, other targets, bounds of its own, and keys of the project to change
with `set`. To fit K and Sy together on both data, remove the two `[[calibration.phases]]`: every
parameter is then fitted at once on every target. To fit another key, add
`[calibration.parameters.<name>]` with `key = "model.thickness"` for instance.
