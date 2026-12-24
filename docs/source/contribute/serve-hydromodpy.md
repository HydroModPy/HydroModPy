---
run: empty
---

# Serve HydroModPy

A server that plays documents written by someone else calls `job`. It takes the document, a
JSON object with the keys of a project file, and the folder where everything happens. It
checks the document before it loads it: plain JSON of a bounded size, one run, no other
project file and no text that leads out of the folder.

`json_schema` gives the form of a document, so a web page can draw its inputs from it.

```python
import threading

from hydromodpy.api.job import job, progress
from hydromodpy.config.schema import json_schema

document = {
    "run": {"name": "demo", "regime": "steady"},
    "site": {"crs": "EPSG:2154", "synthetic": {"size": [1000, 1000], "cells": [10, 10]}},
    "model": {"thickness": "30 m", "K": "1e-4 m/s", "recharge": "0.8 mm/day", "drain": True},
}
form = json_schema()  # the form of a document, for a web page
print(sorted(form["properties"])[:3])

done = {}


def play(folder):
    done[folder] = job(document, folder, seconds=600)


threads = [threading.Thread(target=play, args=(f"jobs/{k}",)) for k in ("a", "b")]
for t in threads:
    t.start()
for t in threads:
    t.join()
for folder in done:
    print(folder, done[folder]["status"], progress(folder)["status"])
```

A document that names a file outside its folder is refused with `E107` before anything runs.
`hosts` names the hosts a data source may ask, none by default, and `seconds` bounds the whole
run. `progress` says where the job is: its last run, whose heartbeat tells a live run from a dead
one, its calibration, or its overview, as {toml}`run.mode` asked.

## From the command line

A portal such as Galaxy or a WPS server often calls a command and not a Python function. `hmp`
reads a `.json` file wherever it reads a `.toml` one: the project, an overlay, a base file. The
document has the keys of a project file, a date is a text, and `null` is a field left empty, which
counts as a key that is not written.

```json
{
  "run": {"mode": "prepare", "until": "site", "name": "nancon"},
  "site": {"outlet": [389285.9, 6816518.7], "snap_window": "150 m", "buffer": "10 %"},
  "data": {"dem": "inputs/dem.tif"},
  "export": [{"variable": "catchment", "file": "nancon.gpkg"}]
}
```

```bash
hmp check request.json -o json
hmp run request.json -o json --allow-host data.example.org --allow-root . --seconds 600
hmp run template.toml --overlay form.json -o json
```

The last line keeps the choices of the portal in a template and lets the form write only its own
keys. The portal always calls `hmp run`, and {toml}`run.mode` in the document says what is played.

With `-o json` the standard output holds JSON and the steps go to the standard error. The
text is an object that starts with `mode`: the description of the run, the summary of the
calibration with its values, or the path of the overview. A project with `[sites]` gives a list,
one object per case, and so does the mode `spinup`, one per cycle. `--slurm` prints the script,
as a JSON text. A failure gives
`{"error": ..., "exit_code": ...}`. The exit code is 0 for a
run that is complete.

These options bound what a run may reach, they do not judge the document. When a stranger writes it
whole, call `job`, which also refuses base files and paths out of the folder.

## What makes two runs safe

Two jobs may run in two threads of one process. A run holds no global state: what bounds it is
a `Call`, passed by argument, with its own stop flag, clock and bounds. It does not change the
working directory, the environment, the logging or the signals.

A script that needs the same without the checks of `job` builds the `Call` itself. `Call.local`
allows every host and path, and `Call.bounded` names them.

`hmp stop <run>` writes the stop flag, which the run reads at each step. To start a run, ask
whether it is alive and stop it over HTTP or from a queue, call `job`, `progress` and
`hydromodpy.call.request_stop`. {doc}`../guides/scale/run-in-docker` gives an image of the library.
