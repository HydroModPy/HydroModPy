# How the model makes streams

HydroModPy does not draw rivers. It computes a {term}`water table`, lets water leave the
{term}`aquifer` where the table reaches the ground, and follows that water down the slope. This
page follows the chain. The equations are in {doc}`/theory/downslope-distance` and
{doc}`/theory/exits`.

## Where water leaves

With {toml}`model.drain`, every open cell has a {term}`drain` at the altitude of the ground. It
releases water when the head rises above the ground and never takes water back.

```{figure} /_static/concepts/streams_and_seepage/method_seepage_drainage_operator.svg
:alt: Sketch of a ground surface and a water table. Water is released where the head exceeds the ground altitude, and elsewhere the cell stays dry.
:width: 90%

Only the cells whose head is above the ground release water.
```

The flow a drain passes for a given rise depends on its {term}`conductance`. Unless you write one
in {toml}`model.drain.conductance`, it is K times the cell area divided by the bed thickness
({toml}`model.drain.bed_thickness`). So the drain follows K, and the extent of the network carries
information on K.

## A seepage cell is a source

The water the aquifer releases to the surface in a cell, summed over every condition that releases
water, decides whether the cell starts a stream. It does when that flux is above the
{term}`seepage threshold`, a share of the mean recharge over the area of the cell. The default
share is 1e-4. It is set with {toml}`calibration.targets.<name>.seepage_threshold` for a
calibration target, and by the option `seepage_threshold` of the network figure. A test on the
flux is used because the water budget fixes the flux, while "the head touches the ground" changes
a lot with the drain conductance. With a threshold of 0 the test is purely geometric.

The seepage map of {ref}`reading-seepage` shows the cells where the water table reaches the
ground. It does not apply the threshold.

## The network

The simulated network is every source cell and every cell its water crosses on the way down. The
slope is the one of the ground on the model cells, with depressions filled so that each cell has a
way out.

```{figure} /_static/concepts/streams_and_seepage/method_simulated_active_postprocess.svg
:alt: Sketch of seepage sources whose outflow is routed downstream and added up, then thresholded into a mask of active cells.
:width: 90%

Sources, routing downslope, then a threshold on the routed flow. The water budget is not changed.
```

The network has no width, depth or velocity. Its shape depends on the DEM and on the cell size.
For the figures of flowing cells, a cell flows only when the routed water reaches a
{term}`visible flow`, {toml}`calibration.targets.<name>.visible_flow`, 1 L/s by default. It is a
convention with no agreed value. Thresholds of 1 to 3 L/s are used for field observation of dry
reaches, and 10 L/s has been used for simulated discharge.

## Why it grows in winter and shrinks in summer

A larger recharge raises the water table. More cells pass the threshold and each sends water
farther down. When the recharge is small the sources retreat into the valley bottoms and the
upstream ends dry first. The network is computed again at every period.

```{figure} /_static/concepts/results/frequency.webp
:alt: Share of months in which each cell of the simulated network of the Nançon catchment flows, high on the main streams, low at the heads.
:width: 75%

Share of the 36 months during which each cell flows, example 04.
```

## What sets its size

Two quantities compete, how fast the ground carries water away and how much water arrives. In a
permeable ground compared with the recharge, the water table stays deep and the network retracts
into the valleys. Otherwise the water table reaches the hillsides. In steady state the extent is a
function of the ratio K over R, so the streams of a map can give K when the recharge is known.
Example 13 does this.

A calibration on several states, or a transient run, reads one network per period.
{toml}`calibration.targets.<name>.state` chooses the one that is scored. The default `auto` takes
the largest yearly extent of a transient run with complete calendar years, and the last state
otherwise. When you give the days compared and they hold no complete year, the run is refused;
`"last"` then reads the last period of these days.

(other-exits)=
## Other ways out

The drain is what lets the aquifer produce streams. The other conditions answer other questions.

| You want | Declare | What you give | What the model computes |
|---|---|---|---|
| The model to decide where water emerges | {toml}`model.drain` | Nothing, or a conductance. | Where the table reaches the ground and how much leaves. |
| A water level held on a side, the sea or named cells | {toml}`model.boundaries` | A head. | The exchange with the aquifer, both ways. |
| Water routed along reaches | {toml}`model.streams` | Reaches, or a network traced from the DEM, with their beds. | The flow along the reaches and the exchange. |
| A lake whose level moves | {toml}`model.lakes` | A footprint and its bathymetry. | The stage and the exchange. |

```{figure} /_static/concepts/streams_and_seepage/method_stream_stage_boundary.svg
:alt: Sketch of a river drawn as a line on the ground. A level is imposed on the line, and the exchange between river and aquifer is computed.
:width: 90%

A held level asks you to know where the river is and how high it stands. A drain asks neither.
```

Routed streams and lakes need MODFLOW 6.

## Comparing with a mapped network

A {term}`mapped network` is the set of streams drawn on a map. The model never reads it. It does
not burn it into the relief, place drains on it or set K from it. It is declared with
{toml}`data.hydrography` and read afterwards.

The lines are first drawn on the model cells. The default,
{toml}`calibration.targets.<name>.drawn_by` set to `crossing`, keeps the cells a line crosses
between two neighbouring centres, one cell wide as in {cite:p}`abherve2023`. The value `touch`
keeps every cell the line meets. The value `heads` keeps only where the map says a stream starts
and lets the slope of the model draw the path below. It helps where field ditches and straightened
reaches follow paths a DEM cannot reproduce. By default the lines are also cut to the catchment.

Then the two networks are compared along the slope, in both directions. {doc}`network-metrics`
says how. Lake cells are left out of both, since a line across a lake is no stream and a lake cell
is no hillslope seepage.

A simulated network counts as evidence only once it is compared with a map that the calibration did
not use ({doc}`what-validated-means`).
