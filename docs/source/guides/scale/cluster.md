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
hmp run project.toml --case 0
```

It plays the first case only. The cases are numbered from 0 to the number of cases minus one.

The data a case needs is downloaded into the data root, which is the project folder unless the
project writes {toml}`data.folder` or you give `--data-root`. If the compute nodes have no network, fill it from the login node first.
`hmp check project.toml --inputs` reads every input of every site, one after the other, and solves
nothing.

## Write the script and submit it

{toml}`sites.slurm` says what one task asks of the cluster:

```toml
[sites.slurm]
partition = "normal"
time = "02:00:00"
cpus = 4
memory = "8 GB"
```

```bash
hmp run project.toml --slurm
sbatch campaign.slurm
```

The first command plays nothing. It writes `campaign.slurm` beside the project file and prints
it: one array of one task per case, and each task runs
`hmp run project.toml --case "$SLURM_ARRAY_TASK_ID"`. The `--data-root`, `--overlay` and `--set`
options you give are copied into the command of the tasks. Add the lines that activate your environment to the script too.

## Collect

```bash
hmp run project.toml --collect
hmp status
```

`--collect` plays nothing and writes the result table, `campaigns/<name>.parquet` and `.gpkg`,
from what the tasks left. A case that did not end is `pending` in it, and so is a case played
before the project changed. To retry, submit the script again: a case that is done is given
back without solving.

A calibration is not split over an array. It runs in one job, and {toml}`calibration.parallel` says how many trials it plays at once.
