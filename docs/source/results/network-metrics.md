# Scoring a simulated stream network

A model makes one network and a map draws another. This page says what the score between them
measures, and what a calibration does with it. The equations are in
{doc}`/theory/downslope-distance`.

## The two networks

The {term}`simulated network` comes from the seepage cells, followed down the slope
({doc}`stream-network`). The {term}`mapped network` is the streams of a map, drawn on the same
cells. A score is a distance between two drawings, and each has its errors. The map holds what
someone chose to draw. The simulation depends on the cell size, the seepage threshold and the
state that is read.

## Downslope distance

The method is the one of {cite:p}`abherve2023`. The distance is the length of the path water
follows downslope, so it cannot cross a ridge.

From each cell of the simulated network, follow the slope until the mapped network is met. The
mean of these walks, D_so, is large when the model makes streams where the map has none. From each
cell of the mapped network, follow the slope until the simulated network is met. The mean, D_os,
is large when the model misses streams of the map.

The two tell opposite stories, so they are kept apart. Two numbers summarise them.

- `distance_gap` is the difference between the two walks. It is zero when excess and deficit
  balance.
- `distance_mean` is their average. It says how far apart the two networks are.

The figures of {ref}`reading-network` colour the cells of the three classes, {term}`valid`,
{term}`excess` and {term}`missing`, and map each walk.

## Diagnostic or criterion

A {term}`diagnostic` is read. A {term}`criterion` is driven to a target by a calibration.
The calibration of K searches the value where the gap crosses zero, and it uses the sign of the
gap to know which way to go.

```{figure} /_static/concepts/results/root_search.webp
:alt: Two panels against K over the mean recharge. Left, the signed gap crossing zero at the kept value. Right, the two mean walks, one falling and one rising, crossing near the same value.
:width: 90%

`hmp.figures.root_search(session)` on example 13. The gap changes sign once, and the two walks
cross at the kept value.
```

A zero gap does not mean that the networks coincide. A large excess and a large deficit can cancel,
so look at the average walk and at the map beside it. The average is large at both ends of a sweep
of K, but nothing places its minimum where the two walks balance, so it is a different estimator.
Use the average to compare two structures that are both balanced.

A straight distance would not do the job. It crosses divides, and a count of cells moves in steps
and has no sign.

## How accurate the score can be

The map is only known to some accuracy, so a walk shorter than that says nothing about the
hydrogeology. The limit is twice the larger of the cell size and the accuracy of the map
({toml}`calibration.targets.<name>.position_accuracy`), unless
{toml}`calibration.targets.<name>.valid_length` sets it. When the average walk is longer than this
limit, the score says so in words. The same length is the accuracy that the width of K is read
against ({doc}`how-sure`).

## What moves a score

Check that two scores were computed the same way before you compare them.

- The seepage threshold changes the simulated network.
- The way the map is drawn, {toml}`calibration.targets.<name>.drawn_by`, moves the mapped cells.
- The cell size sets the steps of the distances.
- A run through time gives one network per period, and the state that is scored matters
  ({toml}`calibration.targets.<name>.state`).
- The permanent streams of a map do not hold the temporary ones.
- Only the cells inside the catchment, active and outside open water enter a score.

The weights of the mean walks are one per cell, or the cell area
({toml}`calibration.targets.<name>.weighting`), which matters on a mesh of uneven cells.

The network figure draws one period. The score of a calibration reads the state asked by
{toml}`calibration.targets.<name>.state`, so the two numbers can differ.
