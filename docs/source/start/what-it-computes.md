# What HydroModPy does

HydroModPy computes, for a catchment, the level of the {term}`groundwater` under the ground from
the relief, the properties of the rock and the water that reaches the {term}`water table`. Where
that level meets the ground, water comes out. The streams of the model are what these
springs feed downhill. This page says what the model computes, from what, with
which assumptions, and when not to use it.

```{figure} /_static/concepts/results/frequency.webp
:alt: Map of the Nançon catchment over 36 months. Cells of the simulated stream network are coloured by the share of months during which they flow, dark along the main streams and pale at the upstream ends.
:width: 75%

{bdg-warning}`Indicative` The dark reaches flow almost every month and the pale upstream ends only
in the wet months. The map does not say which reaches dry up in the field.
`hmp.figures.network(run, show="frequency")` on example 04.
```

The run behind this map is example 04, the Nançon catchment (Ille-et-Vilaine) from 2000 to 2002
with monthly periods. Its parameters are written in the file and nothing was fitted, so the
{term}`run label` of the run is *exploratory*. The calibration of the same catchment is example 13.

## How you ask for it

A project is one TOML file, one section per step. The command `hmp run project.toml` plays it. The
same steps are functions of the Python library, so a script can stop after any of them, change an
array of the model and run it again ({doc}`/start/concepts`). The steps are the
following.

1. The catchment is cut from a {term}`digital elevation model`.
2. The forcing and the observations are read or downloaded.
3. A {term}`mesh` and the layers are built, with properties given per zone, per raster or per cell.
4. A solver computes the heads, in steady state or through time.
5. The run is written in a folder, with its figures and exports.

A {term}`calibration` repeats the solve with other values, compares each trial with observations
and keeps the best one as a run ({doc}`../results/how-sure`).

## What it solves

The solver computes the {term}`hydraulic head` of the saturated ground for every {term}`cell`
and every {term}`stress period`, given the water that arrives, how fast the ground carries and
stores it, and where it can leave. The other results are derived from the head and from the flows.

| Result | What it means in the model | Where to read it |
|---|---|---|
| Water table depth | The ground altitude minus the water table altitude, never negative. | {ref}`reading-depth` |
| Seepage | The cells where the water table reaches the ground. | {ref}`reading-seepage` |
| Baseflow | The water that leaves the aquifer at the surface. | {ref}`reading-discharge` |
| Stream network | The path of this water down the slope of the ground. | {doc}`../results/stream-network` |
| Water budget | What enters the aquifer, what leaves it, and the change of storage. | {ref}`reading-budget` |

In the drain setup of example 04 there is no hydraulic computation of the river. The network is
drawn after the solve from the seepage cells. A routed stream network with reaches is another
option, described on {doc}`../results/stream-network`.

## What it is computed from

| Data | Role | In example 04 |
|---|---|---|
| Relief | The ground, hence where water can leave. It also delimits the {term}`catchment` above the {term}`outlet`. | A 75 m DEM, catchment of about 65 km². |
| Geology | The {term}`hydraulic conductivity` K and the {term}`specific yield` Sy, one value, one per zone or one per cell. | One K of 5e-5 m/s and one Sy of 0.05. |
| Recharge | The water that reaches the water table. It is a record you give or download, or the result of a {term}`soil reservoir` ({doc}`/theory/soil-reservoir`). | A monthly series for the whole catchment. |
| Thickness | The depth of the aquifer. It is an assumption. | 30 m everywhere. |
| Observations | The {term}`mapped network` and gauged discharge. The model does not read them. | BD TOPO streams and the {term}`NANCON station`. |

Where each dataset comes from is on {doc}`../results/where-the-data-come-from`.

## The assumptions to keep in mind

| Assumption | Consequence for reading |
|---|---|
| Example 04 has one unconfined layer of 30 m. | The water table cannot be deeper than the model. No deep aquifer. |
| Example 04 has uniform K and Sy. | The pattern of the water table follows the relief. Geological contrasts are absent. |
| Water leaves through {term}`drains <drain>` on the ground, in one direction. | A river does not feed the aquifer in this setup. |
| The drain conductance is read from K, the cell area and a bed thickness. | A larger K drains more, so the seepage extent carries information on K. |
| Example 04 has one recharge for the whole catchment, averaged per month. | No difference between hillsides and nothing faster than a month. |
| The first period is solved in {term}`steady state`. | It sets the starting water table. |
| One time step per month. | {toml}`run.substeps` cuts each period into several solver steps. Raise it and compare before you trust a fast-changing result. |
| No river hydraulics in the drain setup. | No water level, flood or travel time. |

The soil reservoir has its own assumptions. It does not feel the height of the water table, it
needs {term}`MODFLOW 6`, and snow is rain unless you ask for its snowpack
({toml}`model.soil.snow`).

(other-solvers)=
## Solvers

Example 04 uses MODFLOW 6. The other solvers are MODFLOW-NWT on regular grids, a Boussinesq
solver on triangles, and a linear reservoir that treats the catchment as one store. They do not
support the same boundaries. Routed streams, lakes and the soil reservoir need MODFLOW 6.
Transport of solutes and particle tracking run behind a flow solution. The list of what each
solver accepts is in {doc}`/reference/solvers`.

## What it does not compute

It has no river hydraulics in the drain setup, so no water level, flood wave or storage in the
channel. The groundwater model does not produce surface runoff. Runoff is data you give, or an
output of the soil reservoir. The unsaturated zone is reduced to that reservoir, which is a budget
and no infiltration model. Pumping exists only if you declare wells. A climate projection is only
a replay of the forcing you give.

## When not to use it

HydroModPy is built for shallow, unconfined or weakly confined aquifers at catchment scale, where
the relief, the streams and the geology organise the flow. Do not rely on it, or only with an
expert, for these cases:

- deep or confined aquifers and large sedimentary basins,
- karst, where water moves mostly through conduits,
- floods and river hydraulics,
- decisions at the scale of a field, since a map is read at the scale of the hillside.

The limits of the flow equations are in {doc}`/theory/groundwater-flow`. How far the code has
been tested is on {doc}`../results/what-validated-means`.
