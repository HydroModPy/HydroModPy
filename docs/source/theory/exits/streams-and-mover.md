# Streams and the water mover

A stream network (SFR) routes the water it receives from reach to reach and
exchanges water with the aquifer through its bed. The water mover (MVR) hands
the outflow of one package to another: a drain to a reach, a reach to a lake, a
lake to a reach. Both need MODFLOW 6. A network is a {toml}`model.streams` table.

::::{dropdown} Notation of this page
```{hmp-notation}
ztop reach-bed-top reach-bed reach-manning reach-slope-floor reach-incision reach-size
reach-depth reach-in-out
```
::::

(streams-reach)=
## What a reach is

An SFR network is a set of reaches. Each reach $j$ has a length $L_j$, a width
$w_j$, a gradient $S_j$, a bed top $z^{\mathrm{rtp}}_j$, a bed thickness $b_s$, a
bed conductivity $K_b$ and a Manning roughness $n_M$. It exchanges water with
the aquifer cell under it, and passes its flow to the reach below.

The reaches are the cells that the network traced from the DEM ({toml}`site.streams`)
crosses, cut by the mesh, or the rows of an explicit table of reaches
({toml}`model.streams.<name>.reaches`). An observed network never becomes a reach. With
{toml}`rectify_on_mesh|model.streams.<name>.rectify_on_mesh`, the cells of the traced network
are the seeds of a single-flow-direction channel re-derived on the descent $D$
({doc}`routing-on-the-mesh`): from every seed, the receivers of $D$ are followed one cell at a
time until the trace reaches a lake, a fixed-head cell or a channel cell already traced. The
result is one cell wide, continuous on $D$, follows the thalweg of $D$, and ends at a real
sink. Short parallel stubs beside a longer channel are demoted to hillslope drainage. Each cell
keeps the width, the stream order and the bed properties of the seed whose trace reached it.
The gradient is $S_j = \max(S_j^{\mathrm{delineated}}, S_\mathrm{min})$.

(streams-bed)=
## The bed

The beds of a network are placed by one solve, in two passes. The cell is the hard
constraint and the downhill order the soft one. Each reach has a box from its own
cell:

$$
z^{\mathrm{bot}}_j + b_s + c_b \;\leq\; z^{\mathrm{rtp}}_j \;\leq\; z^{\mathrm{top}}_j - \beta_\mathrm{inc},
$$ (eq-reach-box)

where $z^{\mathrm{top}}_j$ and $z^{\mathrm{bot}}_j$ are the top and the bottom of
the reach cell, $c_b$ is
{toml}`bed_clearance|model.streams.<name>.bed_clearance`, and $\beta_\mathrm{inc}$ is
{toml}`bed_incision|model.streams.<name>.bed_incision`, 0.5 m by default. A
bed never sits above the ground of its own cell. Where the incision is above 0, the
bed may also not sink more than
{toml}`max_bed_sag|model.streams.<name>.max_bed_sag` below the altitude the DEM and the upper bound
give it. An empty box stops the build, names the reach and gives the thickness the bed asks for. Inside the boxes the bed
descends downstream by at least $S_\mathrm{min}$ times the mean length of two
neighboring reaches. Where a traced channel climbs and the box and the order
cannot both hold, the box wins and the build logs the worst step, so a defect of
the trace cannot drag a bed far below the ground of its cell.

(streams-incision)=
### The depth of the bed

A small stream runs in a channel cut into its valley floor, but a DEM pixel of 5 m or more gives the
altitude of the floor. A bed at this altitude puts the water of the channel above the drain of the
ground in the same cell. The bed then loses water that the drain takes at once and gives back to the
reach. The balance closes and the water table is right, but this loop swells `budget_stream` and
`budget_drain_to_mover`, slows the solver and can stop it. It grows with `bed_K`.

{toml}`bed_incision|model.streams.<name>.bed_incision` is therefore 0.5 m by default. It is a depth
for small streams, chosen so that the loop goes away, and no source gives one value for every stream.
A channel measured in the field is better. Three ways to write it:

```toml
[model.streams.main]
bed_incision = "0.8 m"                                  # one depth for every reach
# bed_incision = { by_order = { 1 = 0.3, 2 = 0.5, 3 = 1.0 } }   # one per Strahler order
# bed_incision = 0                                      # the altitude of the DEM, as in version 2
```

- The depth is counted from the top of the cell, and it is a least depth. Where the DEM already puts
  the stream lower than this, the bed does not move, so a channel a fine DEM sees is not dug twice.
- With `by_order`, an order that is not written takes the depth of the order below it. The orders come
  from {toml}`site.streams.order`, on by default. The bed still goes down along the stream: below a
  deep reach, a shallower order stays at the altitude the slope asks for.
- A lower bed drains the aquifer from lower and gives it less water where the stream loses.
- The first layer must hold the depth, the bed and the clearance, 1.6 m with the defaults. A thinner
  one is refused with the keys to change (E405).
- A network written in {toml}`model.streams.<name>.reaches` keeps the `top` of each reach, and
  `bed_incision` is refused beside it.
- A calibration can look for one depth, with the key `model.streams.<name>.bed_incision`.

(streams-flow)=
## Flow and exchange

The flow balance of a reach, the exchange through the streambed and the stage
from Manning's equation for a rectangular section are the MODFLOW 6 SFR package
{cite:p}`langevin2017` (chapter 7; input guide:
[SFR](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-sfr.html)).
HydroModPy fills it as follows.

- The exchange goes through the streambed with a conductance of
  $K_b / b_s$ times the wetted area of the bed, built from
  {toml}`bed_K|model.streams.<name>.bed_K` and
  {toml}`bed_thickness|model.streams.<name>.bed_thickness`.
  The stage uses {toml}`manning|model.streams.<name>.manning` and the
  gradient floored by
  {toml}`min_slope|model.streams.<name>.min_slope`.
- With {toml}`connected_to_aquifer|model.streams.<name>.connected_to_aquifer`
  off, the network is pure routing and has no exchange with the aquifer.
- The inflow of the headwater reaches is split by drainage area. The catchment
  runoff of the period ({doc}`../forcing`) is distributed by length over the reaches
  of the catchment, because the ones the network has in the margin of the mesh are below the outlet
  or in another valley. A {toml}`runoff|model.streams.<name>.runoff` you write goes to every reach. Rain and evaporation are rates, the same on every reach, applied by
  MODFLOW 6 to the reach area.
- A cell that hosts a connected reach has two exits. The bed exchanges water both ways under the
  channel. The drain lets the water table out at the ground of the valley floor beside it, and
  {toml}`model.streams.<name>.route_drainage`, on by default, sends its water to the reach of the cell
  (below). {toml}`bank_drain|model.streams.<name>.bank_drain`, on by default, keeps this drain. The
  example [ex-gwf-drn-p01](https://github.com/MODFLOW-ORG/modflow6-examples/blob/develop/scripts/ex-gwf-drn-p01.py)
  of MODFLOW 6 uses the same packages: a drain in every active cell, moved to the reaches of SFR by
  MVR. `hmp check` and the log of a run say which exits each network has.
- That example puts its beds 1.5 m under the ground in median. Here they lie at least 0.5 m under it
  ([](#streams-incision)). With `bed_incision = 0`, read the sum of `budget_stream` and
  `budget_drain_to_mover`, because both hold the water that goes round.
- With `bank_drain = false`, as in version 2, the bed is the only exit of the cell. The drain had the
  conductance $K A / b$ over the whole cell, the bed has $K_b L w / b_b$ over the channel, often a
  hundred times less. With a low {toml}`bed_K|model.streams.<name>.bed_K` the water table then stands
  above the ground of the valley floor, and `hmp check` warns when the drain would let out more than
  5 times the bed. This choice suits a channel as wide as its cell.
- In a cell much wider than the channel, most of the water leaves by the valley floor. A high
  `bed_K` in place of `bank_drain` also lowers the water table, but sends all the water through the
  bed. Measured beds are mostly between 1e-7 and 1e-3 m/s (Calver, 2001,
  [doi:10.1111/j.1745-6584.2001.tb02343.x](https://doi.org/10.1111/j.1745-6584.2001.tb02343.x)).
- Finer cells along the stream ({toml}`mesh.rivers.cell_size`, or {toml}`mesh.rivers.by_order` for
  one size per Strahler order) bring the drain of the next cell closer to the channel. They reduce the
  rise without removing it, because the cell stays wider than a small channel. With `bank_drain` the
  water table no longer depends much on the size of these cells.

(streams-discharge)=
## The discharge of the catchment

The mesh can take a margin around the catchment ({toml}`site.buffer`), and the network goes on in it
to the edge of the model. The discharge of the station `catchment` is therefore the flow of the last
reach of the catchment, the one a gauge at the outlet sees. The catchment is the basin of $D$, the
one of the table `budgets`. A last reach has no reach of the catchment anywhere below it.

- Several last reaches add up, whether they belong to one network or to several. A river of the next
  valley that only crosses a cell of the catchment does not count.
- When no reach is in the cell of the outlet, the last one above it is read, and the water that the
  mover hands from the drains below it to a reach of the margin is added.
- When the outlet is at a lake, the discharge is what the lake sends out of the model or, by the
  mover, to a reach under the dam.
- When no reach is in the catchment, the discharge is the one of the drains plus the runoff, and the
  run warns.
- Without a delineated catchment, it is all the water the network sends out of the model.

A wider margin still moves this discharge a little, because the groundwater can then cross the
divide.

(streams-storage)=
## The water a channel holds

By default a network stores nothing: what enters it in a step leaves it in the same step. With
{toml}`storage|model.streams.<name>.storage` on, the water in the channel enters the balance of
each reach (the `STORAGE` option of SFR, a kinematic wave):

$$
L_j w_j \frac{y_j(t) - y_j(t - \Delta t)}{\Delta t} =
Q^{\mathrm{in}}_j - Q^{\mathrm{out}}_j,
$$ (eq-reach-storage)

where $y_j$ is the depth of water in the reach, $Q^{\mathrm{in}}_j$ all that enters it (the reaches
above, runoff, rain, aquifer, mover) and $Q^{\mathrm{out}}_j$ all that leaves it. A flood then takes
time to go down the network and arrives lower. In a wide channel it travels at $5/3$ of the speed of
the water, so it crosses 10 km in two or three hours. With steps of a day or more this changes almost
nothing. It is of use with steps of an hour, or for a very long network.

The first transient step needs the water already in the channel. It comes from the run or the
steady solve the model starts from. When the first period is steady, or when the start is only a
head, one more steady solve of the first period gives it. A steady run stores nothing.

MODFLOW 6 remembers two flows per reach, in and out, and accepts one stage to start from. A run cut
in windows, or started from another run, in the middle of a flood is therefore close to the run in
one piece and not equal to it. On a channel of 10 km with steps of an hour, the outflow moved by
1.7 % of the rise of the flood, and came back to the same values once the flood had gone.

(streams-numerics)=
## The numerical choice

MODFLOW 6 can skip the extra Picard iterations of SFR when the reaches are
numbered from upstream to downstream. HydroModPy numbers them that way and sets
the maximum to 1, except when `route_drainage` is on. The mover then feeds the
reaches, and that exchange belongs to the nonlinear coupling, not to the routing
order: one pass per outer iteration would let the inflow creep while the head has
settled.

(streams-mover)=
## The water mover

The MVR package takes water from a provider, a feature of one package, and gives
it to a receiver, a feature of another, by a rule (FACTOR, UPTO, EXCESS or
THRESHOLD) {cite:p}`morway2021mvr`; input guide:
[MVR](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-mvr.html).
HydroModPy writes records for three connections, and writes MVR last, after every
package it names.

| Provider | Receiver | Rule | Set by |
|---|---|---|---|
| a drain cell of the basin | the first reach or lake met on $D$ | FACTOR, value 1 | {toml}`route_drainage\|model.streams.<name>.route_drainage` |
| a terminal reach | a lake | the rule of the network | {toml}`outflow_to_lake\|model.streams.<name>.outflow_to_lake` |
| a lake outlet | another lake, a reach, or the reach at the foot of the dam | the rule of the outlet | `mover.rule` of the outlet ({toml}`model.lakes.<name>.outlets`) |

```{eval-rst}
.. plot:: theory/figures/exits_mover.py
   :alt: A graph of boxes. A drain cell of the basin sends its water by FACTOR 1 to the first reach or lake met on D; the network routes it to a terminal reach, which sends it to a lake; a lake outlet sends water to a dam-foot reach or another lake.

   The three connections of the mover. The orange arrows are MVR records, with
   their rule and the key that sets them. The dashed arrow is the routing of SFR
   itself.
```

(streams-route-drainage)=
## Routing the hillslope drainage

With `route_drainage`, every drain cell in the basin of $D$ hands its whole
outflow to the water body it would physically reach. The walk starts at the
drain cell and follows the receivers of $D$, the version that stops on a
fixed-head cell. It ends at the first connected reach cell or lake cell. A cell
whose chain leaves the model first keeps a plain drain, and so does a cell outside
the basin.

The basin is the set of cells whose chain passes through the catchment outlet.
The outlet follows the rule of the stream criterion: the most drained cell near
the outlet the catchment was closed on, else inside the catchment polygon, else
the largest basin of the domain. A synthetic domain, such as the box of a validation
case, has no catchment polygon and no outlet. Its basin is the largest basin of the
domain, which closes no catchment, and the budget of its run holds the domain row only.

On a quad mesh $D$ steps along diagonals, and a chain can cross a reach between
two cells that only touch at a corner. When both cells beside a diagonal step are
reach cells, the walk ends on the lower of the two.

The provider of a record is the position of the drain in the list of its period.
The drain must therefore be static, with a single period of data: a series of
conductances would renumber the providers and send the water to the wrong place,
and the build refuses it. The budget stores the part the mover took as its own
field, `budget_drain_to_mover`.

## Assumptions

- A reach is one cell wide, has one downstream reach (or the declared
  bifurcation), and has a rectangular section.
- The bed of a reach and its cell are one: the reach exchanges with the cell
  under it.
- Water routed by the mover reaches its receiver in the same period.

## Limits

- **SFR and MVR need MODFLOW 6.** A file that declares a stream network with another solver is
  refused.
- **One network per model.** MODFLOW 6 refuses a second {toml}`model.streams` table.
- **A bed near the water table toggles.** MODFLOW 6 switches a reach between connected and
  disconnected at $z^{\mathrm{rtp}}_j - b_s$. A bed placed near the depth the water table
  reaches in a season can change state at every outer iteration and stall the solve. The box of
  {eq}`eq-reach-box` keeps every bed inside its cell for this reason.
- **No overland flow beyond SFR and the mover.** The runoff reaches the streams as a forcing,
  not through the ground.
