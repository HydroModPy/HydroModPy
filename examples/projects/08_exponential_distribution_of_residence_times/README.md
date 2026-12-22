# Example 08: the exponential distribution of residence times

A synthetic hillslope, 1000 m long, 20 m wide and 10 m thick, over a flat substratum, fed by a
uniform recharge of 1 mm/day and drained by a stream on its west edge. Steady state, one particle
in each cell, tracked until it leaves. MODFLOW 6 solves the flow and its PRT follows the water.
A run takes about 7 s.

## The files and the commands

- `project.toml`: the model, its figures and its exports. The domain is built from the grid of
  `[site.synthetic]`, so the example needs no data file.
- `py1_run_and_plot.py`: plays `project.toml` one step at a time with `hmp.prepare`, prints the
  site and the six layers of the Model, runs the project, sets the water table against the Dupuit
  parabola, prints the water budget, and runs a second model with half the recharge, changed by
  hand with `dataclasses.replace`. It prints the travel times beside tau and draws the section and
  the residence times again, under `summary/`.

From this folder: `hmp run project.toml`, then `python py1_run_and_plot.py`.

## The model

The ground is flat at 10 m, the base of the aquifer at 0 m. The grid has 100 columns of 10 m and
two rows. K is 15 m/day, 15000 times the recharge, Sy and the porosity of the particles are 0.1.
The stream is a fixed head of 5 m on the west edge (`[model.boundaries]`), the other edges are
closed, and the water that reaches the ground drains there, but the water table stays under it.
MODFLOW 6 refuses a fixed head under the bottom of its cell, so the top layer takes the upper
half of the aquifer and five layers of 1 m share the half below.

For a flat aquifer under a uniform recharge R, the Dupuit equation gives
h(x)^2 = h0^2 + R x (2 L - x) / K. It reaches 9.57 m at the divide and the model gives 9.54 m,
with no gap larger than 7 cm. The recharge enters at 19.8 m3/day and leaves through the fixed
head at 19.9 m3/day, a water balance error of 0.4 %.

## The particles

PRT tracks forward only. One particle starts in each cell and travels with the flow until it
reaches the stream. The two particles of the stream cells leave at once, so 198 remain. A
well-mixed store of volume V that gets a flow Q empties as exp(-t / tau) with tau = V / Q; for
the aquifer tau = n h / R. It is 2.24 years, and the mean travel time of the particles is
2.23 years. The median is 1.40 years, 0.63 of the mean, where an exponential law gives 0.69. The
slowest particle leaves after 13 years. Halving the recharge raises the mean to 3.7 years, less
than twice, because the water table and the store V fall too.

## What a run writes

- `runs/hillslope_example_08/figures/`: the water table in a section from the stream to the
  divide, and the share of the particles still in the aquifer against the exponential law.
- `runs/hillslope_example_08/exports/`: the water budget as CSV, and the
  pathlines as GeoPackage, one line per particle with its travel time in seconds.
- `summary/figures/`: the figures the script draws, outside the sealed run.
