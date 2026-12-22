# Example 07: a hillslope that drains by recession, against a closed-form solution

A flat hillslope, 1000 m long and one 20 m cell wide, over a flat substratum at 0 m, with a
stream on its west edge. A pulse of recharge of 33 mm/day fills the aquifer for 29 days after a steady day, then
970 days without recharge empty it through the stream. The discharge of the falling limb is
compared with the late-time solution of the non-linear Boussinesq equation. MODFLOW 6 solves the
flow, in about fifteen seconds. The example reads no data file: the domain is built by
`[site.synthetic]` and the recharge is written in `project.toml`, one value per day.

## Commands

```bash
hmp check project.toml
hmp run project.toml
python py1_run_and_plot.py
```

## The model

The ground is flat at 100 m and the base of the aquifer is flat at 0 m, so the aquifer is 100 m
thick. The grid is one row of 50 cells of 20 m. K is 0.33 m/day (3.819444e-6 m/s), Sy is 0.01 and
Ss is 1e-5 1/m. The stream is a fixed head of 0 m on the west edge, the other edges are closed,
and every cell drains at the ground surface. The run has 1000 daily stress periods; the first
one is steady, under the mean recharge of 0.99 mm/day. The aquifer is one layer: MODFLOW 6
refuses a fixed head below the bottom of a cell, and one layer is the depth-integrated aquifer
that the Boussinesq solution describes. At 1 % of Sy the pulse lifts the water table to the
ground over the eastern half: 100 m at the top on day 30, 89.31 m on day 90, 37.68 m on day 500
and 21.84 m on the last day. The water balance closes to 0.0073 % at the worst day.

## The recession

The stream is a fixed head, not a drain, so its flow is the `constant_head` term, which
`hmp.figures.recession` plots on the Brutsaert-Nieber plane. After the pulse the discharge
falls as -dQ/dt = a Q^b. The late-time solution of Boussinesq (1904) gives b = 3/2 and

    a = 4.804 K^(1/2) L / (Sy A^(3/2))

for an aquifer of area A drained through a stream of length L, with K in m/day and the drainable
porosity equal to Sy. Per metre of stream drained from both banks, L = 1 m and A = 2 x 1000 m2,
which gives a = 3.09e-3 m^-3/2 day^-1/2. The script leaves out the first 90 days and sets the
909 falling days against the line: the fitted exponent is 1.497, and the mean gap of the
simulated rate to the line is +0.008 in log10, that is +1.9 % on a, 0.08 at most just after day
90, when the water table is still near the ground.

## The script

`py1_run_and_plot.py` plays the project one step at a time: the synthetic domain, the Model, then
`hmp.run`. It reads the head of five days, draws three sections and the recession plane with
`hmp.figures.*`, and computes the exponent from `hmp.figures.recession_table`. It ends with one
change by hand, `dataclasses.replace(model, K=2 * model.K)`, which empties the hillslope faster: 22.31 m at the top on day 500 instead of 37.68 m. `runs/` holds the run, `summary/` the figures.
