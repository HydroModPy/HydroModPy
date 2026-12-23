---
run: windows
---

# Long transient runs in windows

A transient run over many years in daily periods can take hours. When I cut it into windows,
each window is a run of its own, sealed when it ends. A stop, a crash or a power cut then costs
me the window in progress and nothing before it.

## Cut the run

I give the length of a window to {toml}`run.chunk`, a calendar length with its unit. The starter
made by `hmp init` shows it on one year of months:

```toml
[run]
chunk = "3 months"
```

With these lines added to the keys of `[run]`, `hmp run project.toml` plays four windows,
`demo_w1` to `demo_w4`. Each one starts from the last state of the window before it. From ten
windows the numbers have two digits, so the names sort in order. The last window may be shorter.

The windows start at {toml}`run.start`. Every edge must fall on the end of a stress period, so
with periods of seven days a length of `"1 month"` is refused. The message names the edge.
For hydrological years, start the run on the first of October.

The model is built once for the whole run and then cut in time, so the windows give the numbers
of the run in one piece. A function that {doc}`changes a forcing <change-a-forcing-during-a-run>`
cannot be used, because it counts its time from the start of the run.

## Stop, and start again

```bash
hmp stop demo_w3                     # from another terminal, while it runs
hmp run project.toml
```

`hmp stop` writes a flag in the run folder. The run reads it between two steps and ends
`stopped`, and the chain ends with it. A plain `hmp run` gives back the completed windows and
goes on from there. `hmp run project.toml --resume` takes the stopped window again in its own
folder.

## Read the windows

`hmp run` prints the last window. In Python, `run.chain()` gives every window of the chain:

```python
import hydromodpy as hmp
import pandas as pd

run = hmp.run(hmp.config.load("project.toml"))
discharge = pd.concat([part.series("discharge") for part in run.chain()])
print(len(run.chain()), len(discharge))
```

An export of the project runs on each window it covers. A figure of the project is drawn for the
last window.
