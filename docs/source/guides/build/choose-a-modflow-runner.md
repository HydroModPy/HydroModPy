# Choose a MODFLOW runner

{toml}`solver.runner` says how MODFLOW 6 is run. `"api"`, the default, runs the library `libmf6`
and `"subprocess"` runs the program `mf6`. Both give the same numbers.

Keep the default. It is faster on long transient runs because no budget file is written, and it is
the only runner that lets {doc}`a function change a forcing <change-a-forcing-during-a-run>`, sets
the runoff of the exposed band of a lake, and finishes a run whose last step is cut by the
adaptive time step.

Use the program for a MODFLOW version that HydroModPy has not tried, or on a machine without the
library. Point `HMP_BIN` to the folder of that version.

```toml
[solver]
runner = "subprocess"
```
