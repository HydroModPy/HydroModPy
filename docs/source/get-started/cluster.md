# On a cluster

A project of {doc}`many catchments <many-catchments>` runs on a Slurm cluster as a job array,
one task per case. Each case has its own run folder and its own record, so two tasks never
write the same file.

```{warning}
The generated script has not been played under a real Slurm scheduler. Read it before the first
submission, and try a single case first.
```

## Try one case

From the folder of the project, on the login node:

```bash
hmp campaign project.toml --case 0
```

It plays the first case only. The cases are numbered from 0 to the number of cases minus one.

The data a case needs is downloaded into the data root, which is the project folder unless you
give `--data-root`. If the compute nodes have no network, fill it from the login node first.
With a `[calibration]` section, `hmp calibrate project.toml --dry-run` reads every input of every
site and solves nothing.

## Write the script and submit it

```bash
hmp campaign project.toml --slurm --partition normal --time 02:00:00 --cpus 4 --memory "8 GB"
sbatch campaign.slurm
```

The first command plays nothing. It writes `campaign.slurm` beside the project file and prints
it: one array of one task per case, one CPU each, and each task runs
`hmp campaign project.toml --case "$SLURM_ARRAY_TASK_ID"`. The `--overlay` and `--set` options
you give are copied into the command of the tasks. `--data-root` is not, so add it to the file
by hand if you use one. Add the lines that activate your environment to the script too.

## Collect

```bash
hmp campaign project.toml --collect
hmp status
```

`--collect` plays nothing and writes the result table, `campaigns/<name>.parquet` and `.gpkg`,
from what the tasks left. A case that did not end is `pending` in it, and so is a case played
before the project changed. To retry, submit the script again: a case that is done is given
back without solving.

A calibration is not split over an array. `hmp calibrate` runs in one job, and
{toml}`calibration.parallel` or `--parallel` says how many trials it plays at once.
