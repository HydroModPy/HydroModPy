# Reading the results

This page reads the main figures of two runs of the Nançon catchment. Most maps come from example
04, a monthly run from 2000 to 2002 whose parameters were not fitted. The maps of the comparison
with the mapped streams come from example 13, where K and Sy are calibrated. Each figure is a
function of `hydromodpy.figures`, and `hmp figure <run>` lists the ones a run can draw.

## Three rules before reading

A snapshot map shows one period. In example 04 the depth and seepage maps show October 2002, in
the dry end of the record, so they show a small network. A map of a wet month shows much more.

A stream is one cell wide, 75 m in example 04 and 150 m in example 13. So a map is read at the
scale of the hillside ({term}`resolution`).

A result that the calibration sought is expected to look right. Its agreement is not a test
({doc}`what-validated-means`).

The badge under each figure says which kind of evidence it carries.

- {bdg-success}`Numerical check` A check of the computation itself.
- {bdg-info}`Calibrated` The agreement was sought by the calibration.
- {bdg-warning}`Indicative` The result was not fitted, and no test on unseen data backs it.

The footer of a figure carries the {term}`run label`, which is a statement about the whole run.

(reading-depth)=
## Water table depth

```{figure} /_static/concepts/results/depth.webp
:alt: Map of the water table depth of the model domain in October 2002, from blue near the ground to red deep, with the seepage cells in black and the outline of the catchment.
:width: 75%

{bdg-warning}`Indicative` `hmp.figures.map(run, "water_table_depth", time="2002-10-15",
overlays=["seepage", "outline"], limits=(0, 15))`.
```

Each cell shows the distance from the ground down to the water table, zero where the water
reaches the ground. Blue valleys hold water close to the surface and red
{term}`interfluves <interfluve>` hold it deep. The black cells seep. The map covers the whole
model domain, so read inside the outline.

The colour bar was cut at 15 m, so everything deeper has the same colour. The model itself is
30 m thick. In this month about 2 % of the cells of the catchment have their water table within
half a metre of the bottom, which means "at the bottom of the model" and no measured depth. With
a uniform K and drains on the surface, a shallow water table in the valleys follows from the
setup. No piezometer is compared with this map.

(reading-seepage)=
## Seepage cells

```{figure} /_static/concepts/results/seepage.webp
:alt: Map of the seepage cells in October 2002, isolated blue cells and short lines inside and around the catchment outline.
:width: 75%

{bdg-warning}`Indicative` `hmp.figures.map(run, "seepage_mask", time="2002-10-15",
overlays=["outline"])`.
```

A blue cell is one where the water table reaches the ground. It is a point where water appears,
and no stream yet. In the catchment 189 cells of 11 490 seep in October 2002, against 801 in
January 2001. The extent depends on K, and the discharge at the outlet depends much less on it.
This is why the streams are used to calibrate K. A seepage cell says nothing about the flow that
comes out of it.

## The simulated network through time

The map at the top of {doc}`../start/what-it-computes` colours each cell by the share of the 36 months in
which it flows, its {term}`persistence`. A cell flows when it lies downslope of a seeping cell and
carries at least the {term}`visible flow`, 1 L/s by default ({doc}`stream-network`). The first
year is the {term}`spin-up` and is counted too. A reach that dries for two weeks does not appear
with monthly periods.

```{figure} /_static/concepts/results/expansion.webp
:alt: Two panels from 2000 to 2002. Above, the share of the catchment whose cells flow each month. Below, simulated and observed discharge.
:width: 90%

{bdg-warning}`Indicative` `hmp.figures.network_expansion(run)`.
```

The upper panel shows the network growing in winter and shrinking in summer, above the discharge
that goes with it. No field observation of dry reaches is compared with it.

(reading-network)=
## Comparison with the mapped network

```{figure} /_static/concepts/results/agreement.webp
:alt: Map comparing simulated and mapped streams of the calibrated run, with cells on both in blue, simulated only in rose and mapped only in green.
:width: 75%

{bdg-info}`Calibrated` `hmp.figures.network(run, show="agreement", time="2002-10-15")` on example
13.
```

Blue cells are on both networks ({term}`valid`), rose cells only on the simulated one
({term}`excess`) and green cells only on the map ({term}`missing`). Look for little rose and
little green together. Most of the green sits at the upstream ends and on side branches.

This map shows one dry month. The calibration of K compared the map with a steady state under the
mean recharge, so the distances in the title are not the ones of the calibration. The mapped
network holds only the streams someone drew, and an excess can be a real stream that the map
ignores.

```{figure} /_static/concepts/results/distance.webp
:alt: Map of the downslope distance from each cell of one network to the other, mostly short, with long walks at a few upstream ends.
:width: 75%

{bdg-info}`Calibrated` `hmp.figures.network(run, show="distance", time="2002-10-15")`.
```

This map does not count cells. It colours each cell of one network that is absent from the other
by the distance water walks downslope to reach it. The title gives the mean walk in each direction.
The pale cells are the branches of the map that the model misses in this month.
{doc}`network-metrics` says how these become a score.

(reading-discharge)=
## Simulated and observed discharge

```{figure} /_static/concepts/results/hydrograph.webp
:alt: Monthly recharge above, and below simulated and observed discharge at the Nançon outlet from 2000 to 2002 on a logarithmic axis.
:width: 90%

{bdg-warning}`Indicative` `hmp.figures.hydrograph(run, scale="log")` on example 04.
```

The line is the simulated discharge at the {term}`outlet`, the drain flow plus the
{term}`runoff` given as data. The dots are the gauge averaged over each month. A logarithmic axis
gives low flows the same weight as floods.

The title gives the scores of the whole run, an {term}`NSE` of 0.88 and a
{term}`percent bias` of +9 %. A positive bias means that the model gives more water than was
measured. Without the year 2000 the NSE is 0.97, so the first year, which still carries the
initial state, weighs a lot. Parameters were not fitted here, yet a good total does not prove the
groundwater part, since the runoff is an input.

`run.score()` and `run.score(metric="pbias")` give the two numbers of the title, and
`run.score(period=("2001-01-01", "2002-12-31"))` gives the NSE without the year 2000.

(reading-budget)=
## The water budget

```{figure} /_static/concepts/results/water_budget.webp
:alt: Stacked monthly budget terms of the catchment from 2000 to 2002, recharge and storage release above zero, drain flow and storage uptake below, and their means over the run.
:width: 90%

{bdg-success}`Numerical check` for the closure, {bdg-warning}`Indicative` for the values.
`hmp.figures.water_budget(run)`.
```

Above zero is what enters the aquifer and below zero what leaves it, in mm per day over the
catchment. Recharge enters and the drains take water out. The storage term takes both signs. In
winter the aquifer stores part of the recharge, and in summer it releases it, which sustains the
{term}`baseflow`. The term "Across the divide" is the water that leaves or enters the catchment
under its boundary.

The closure of the budget says that the solver conserved water, here to within 0.0001 %. It says
nothing about whether the model is right. The values are what was put in as recharge and what K
and Sy allow to store.

## Other figures

The list of figures and their options is in {doc}`/reference/figures`. Many figures, such as
`hydrograph` and `water_budget`, have a companion `_table` function that returns the numbers they
draw. For a piezometer, the
simulated head against the measured one shows both the season and the offset in metres, and a
model can follow the first and miss the second. A flow duration curve forgets the order of
events, so two very different years can give the same curve.

The terms are defined in the {doc}`glossary </reference/glossary>`, and the example files are
described in {doc}`/start/example-04`.
