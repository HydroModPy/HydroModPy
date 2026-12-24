# The groundwater flow problem

What head does the aquifer hold, in every cell and at every time? This page gives
the geometry HydroModPy builds for that head, the properties that enter it and the
state it starts from. The flow equation itself is MODFLOW's and is read at its
source. For the same subject in plain words, see
{doc}`../start/what-it-computes`. What each solver supports is listed in
{doc}`../reference/solvers`.

:::{note}
**Scope.** Three flow solvers read the same `[model]` section: MODFLOW 6 (the
default), MODFLOW-NWT and the in-house Boussinesq solver. They solve the same
physical problem and not the same discrete equations. The balance of the two
MODFLOW solvers is in {ref}`gwf-equation`. The Boussinesq form is on
{doc}`boussinesq`. What enters and leaves the aquifer (recharge, drains, streams,
lakes, wells) has its own pages: {doc}`forcing`, {doc}`soil-reservoir` and
{doc}`exits`. Where the one-layer reading stops being true is at the end of
{ref}`gwf-limits`.
:::

::::{dropdown} Notation of this page
Lengths are in meters, time in seconds, and elevation is positive up. A key
accepts a value with its unit ("30 m", "5 m/day"); the code converts it before it
builds the solver input. Every symbol of the site is on {doc}`notation`.

```{hmp-notation}
depth period step nsub head head0 ztop zbot thickness satthick length-flow hc zs raster
offset scale hmin layer nlay layer-share decay k kz anisotropy ss sy depth-factor dc fmin
recharge recharge-mean package-flow cell cell-area conductance face-width face-distance
tol-spinup
```
::::

(gwf-domain)=
## The domain

Two surfaces bound the aquifer.

**The top** $z_\mathrm{top}$ is the digital elevation model of the catchment,
read from the sources of {toml}`data.dem`. By default the grid takes the value of
the DEM at the center of each cell, and nothing else moves the top.
{toml}`model.top.statistic` can ask for a statistic over the pixels of the cell
instead, with a lower value for the cells that hold a channel ({ref}`mesh-top`).

**The bottom** $z_\mathrm{bot}$ comes from one of the two keys of `[model]` that
place it: `thickness` (a depth under the ground) or `bottom` (an altitude). Each
takes one value or a map of {toml}`data.maps`, and neither written means a
thickness of 50 m:

| Key | Form | Bottom | Extra keys |
|---|---|---|---|
| {toml}`model.thickness` | `value` | $z_\mathrm{bot} = z_\mathrm{top} - H$ | |
| {toml}`model.thickness` | `map` | $z_\mathrm{bot} = \min\bigl(z_\mathrm{top} - \lambda Z_r + \zeta,\ z_\mathrm{top} - H_\mathrm{min}\bigr)$ | {toml}`scale|model.thickness.scale` $\lambda$, {toml}`offset|model.thickness.offset` $\zeta$, {toml}`min_thickness|model.thickness.min_thickness` $H_\mathrm{min}$ |
| {toml}`model.bottom` | `value` | $z_\mathrm{bot} = z_s$, kept 1 m under low ground | |
| {toml}`model.bottom` | `map` | $z_\mathrm{bot} = \min\bigl(Z_r + \zeta,\ z_\mathrm{top} - H_\mathrm{min}\bigr)$ | {toml}`offset|model.bottom.offset` $\zeta$, {toml}`min_thickness|model.bottom.min_thickness` $H_\mathrm{min}$ |

A map kind reads a raster of {toml}`data.maps` in meters: a thickness raster for
`thickness`, an elevation raster on the datum of the DEM for `bottom`. The raster
must cover the whole extent the domain is built on, {toml}`site.extent` included
when it is `"box"`; a cell without a value stops the run. Where the rule would
bring the bottom within $H_\mathrm{min}$ of the top, the cell is lowered to
$z_\mathrm{top} - H_\mathrm{min}$ and a warning counts the cells; when every cell
needs it, the run is refused, since no aquifer would remain. A flat `bottom` is
an elevation, not a depth: where the land surface drops to it, the bottom follows
1 m under the ground, and a flat bottom above the top everywhere is refused.

```{eval-rst}
.. plot:: theory/figures/gwf_depth_models.py
   :alt: Four cross-sections of one valley, each with the top and the bottom of the aquifer that one rule gives.
   :caption: The four rules of the bottom on one valley, as ``bottom_of`` returns them. Look at the
      valley floor of the two map kinds: where the raster bottom (dotted) comes within
      :math:`H_\mathrm{min}` of the top (8 m here), the cells (dots) are lowered to
      :math:`z_\mathrm{top} - H_\mathrm{min}`.
```

Take a top of 120 m everywhere and a thickness raster that holds 40 m in every
cell but one, which holds 0.5 m. The table gives the bottom of that cell, as
`bottom_of` returns it (the check ran the function).

| Rule | Raster value | $\zeta$, $\lambda$ | Bottom |
|---|---|---|---|
| `thickness` map | 40 m | 5 m, 1 | 85 m |
| `thickness` map | 40 m | 0 m, 2 | 40 m |
| `thickness` map | 0.5 m, with $H_\mathrm{min} = 1$ m | 0 m, 1 | 119 m, with a warning |
| `bottom` map | 85 m | -5 m | 80 m |

The thickness of an aquifer is an assumption in this model, not a result. No
equation below estimates it. In the code: `hydromodpy/model/column.py`
(`bottom_of`) and `hydromodpy/model/surface.py`.

(gwf-layers)=
## The solver grid and its layers

The grid samples $z_\mathrm{top}$ and $z_\mathrm{bot}$ at the center of each cell
(the cell layout is on {doc}`mesh`). A cell with no finite value in either
surface becomes inactive in every layer. The grid is refused when
$z_\mathrm{bot} \ge z_\mathrm{top}$ on a valid cell ({ref}`mesh-acceptance`).

The thickness is then cut into layers. The bottom of layer $j$ is

$$
z_{\mathrm{bot},j} = z_\mathrm{top} - H\,p_j ,
\qquad p_{n_\mathrm{lay}} = 1 .
$$ (eq-layer-bottom)

The shares $p_j$ are the same for every cell. Four rules build them, chosen by
the key {toml}`model.layers` writes:

| Written | $p_j$ |
|---|---|
| `n` alone | $j / n$ |
| `n` with {toml}`growth|model.layers.growth` $\rho$ | $(1 - \rho^{j}) / (1 - \rho^{n})$ |
| {toml}`shares|model.layers.shares` | the running sum of the list, which must sum to 1 |
| {toml}`surfaces|model.layers.surfaces` | the base of each named layer, not a share ({ref}`mesh-layer-surfaces`) |

The `growth` rule needs $\rho > 1$, and the file is refused otherwise: the layers
then thicken with depth. With $\rho = 2$ and four layers they hold 1, 2, 4 and 8
fifteenths of the column, from the top down. Nothing written gives one layer,
$p_1 = 1$, and the column is one cell. MODFLOW 6 and MODFLOW-NWT both read
`[model.layers]`, so a project has one layering whatever solver runs it.

```{eval-rst}
.. plot:: theory/figures/gwf_layers.py
   :alt: Four columns of 100 m, each cut into four layers by one rule.
   :caption: Four layers in a column of 100 m, from ``layer_proportions``. Look at
      the growth columns: the larger :math:`\rho`, the thinner the top layer and the thicker
      the bottom one.
```

**What the layers can represent.** Every layer reuses the planar cells and their
connections. With shares, only the top and the bottom of the column vary from cell
to cell, and geology varies through the properties of each layer and cell
({ref}`gwf-properties`). With surfaces, the base of each layer varies too, and a
layer thinner than its {toml}`min_thickness|model.layers.surfaces` is pinched
out: its cell becomes a vertical pass-through cell, `idomain = -1`, or keeps the
minimum thickness ({ref}`mesh-layer-surfaces`). A pass-through cell holds no
head, and MODFLOW 6 connects the cells above and below it. A change of the plan
from one layer to the next, or a connection that is not the one of the plan, is
not represented. MODFLOW 6 builds every grid, structured or not, as a vertex grid
(`DISV`), never as `DISU`. The Boussinesq solver has no layers: it works on one
triangle per column. In the code: `hydromodpy/model/layers.py`.

(gwf-properties)=
## The properties

Each property is a key of `[model]`: one value for the whole domain, one value per
zone of {toml}`model.zones`, or a map of {toml}`data.maps`. How each form becomes
one value per cell is on {doc}`solvers/field-to-cell-parameter-transfer`. A table of values
per zone, named by `path`, is read from the folder of the project.

| Property | Needed by a steady run | Needed by a transient run |
|---|---|---|
| MODFLOW 6 and MODFLOW-NWT | $K$ | $K$, $S_y$, $S_s$ |
| Boussinesq | $K$ | $K$, $S_y$ |

The Boussinesq solver reads no $S_s$. A transient model that declares properties
fills a missing $S_y$ or $S_s$ with the default of a weathered bedrock, 0.05 and
$10^{-5}$/m; in a steady run a missing one is read as zero. A storage that is zero
where a transient period reads it stops the run. A $K$ that is zero, negative or not finite on an
active cell is refused, and so is a zone map that does not cover the domain. A
minimal model:

```toml
[model]
K = "1e-4 m/s"
Sy = 0.05
Ss = 1e-5
```

**A depth factor.** A property can carry a `profile`: the value of layer $j$ in a
column is the value of the property times $f(d_j)$, where $d_j$ is the depth of
the middle of the layer below the ground. {toml}`read_at|model.K.profile.read_at`
moves that point to the top or the base of the layer, or takes the ground for the
first layer and the base for the others (`surface_then_base`). For a `depth`
(exponential decay of length $d_c$):

$$
f(d) = e^{-d/d_c}, \qquad \text{or } \max\bigl(e^{-d/d_c},\ f_\mathrm{min}\bigr)
\text{ when } f_\mathrm{min} \text{ is set.}
$$ (eq-depth-factor)

Without {toml}`min_factor|model.K.profile.min_factor`, the factor has no floor and
tends to zero with depth. The decay length can also follow the ground elevation
$z_\mathrm{top}$ of the column: with {toml}`depth_high|model.K.profile.depth_high`,
$d_c$ goes linearly from {toml}`depth|model.K.profile.depth` at
{toml}`ground_low|model.K.profile.ground_low` to the high value at
{toml}`ground_high|model.K.profile.ground_high`. A weathered zone that thins under
the hills is written so. A table of {toml}`depths|model.K.profile.depths` and
{toml}`factors|model.K.profile.factors` gives a linear or stepwise interpolation,
equal to the first and last factor outside the table. With one layer, $d_j$ is
half the thickness. A profile on fewer than five layers is warned about when the
file is read. Take a column of thickness $H = 2.5\,d_c$: one layer puts the
layered transmissivity off by $-22\,\%$, three layers by $-2.8\,\%$, and five
layers by $-1.0\,\%$ against the integral of the profile over the column.

```{eval-rst}
.. plot:: theory/figures/gwf_depth_factor.py
   :alt: The exponential depth factor against depth, with and without a floor, and the value of each layer.
   :caption: The depth factor for :math:`d_c = 20` m, from ``vertical_factor``.
      Each layer of a four-layer growth column takes the factor at its center (dots), not
      an average over its thickness. Look at the deepest layer: without a floor its
      factor would be 0.026, with :math:`f_\mathrm{min} = 0.05` it stays at 0.05.
```

**Vertical conductivity.** $K_z$ is the declared {toml}`model.Kv`, else $K$
divided by {toml}`model.K_over_Kv` (1 when neither is written); the two keys are
mutually exclusive. A `Kv` that is not positive is refused. In the code:
`hydromodpy/model/properties.py` (`k33_of`, `map_properties`).

(gwf-tensor)=
### The conductivity tensor

The `NPF` package of MODFLOW 6 reads the tensor by its principal values, $K$ along
the first axis, {toml}`model.K22` along the second and $K_z$ along the third, and
by three angles {cite:p}`langevin2017`. `K22` is the conductivity along the second
axis, and MODFLOW 6 takes $K$ when it is left out. {toml}`model.angle1` turns the
first axis from east towards north, counter-clockwise, so it is not a compass
azimuth and N30E reads `angle1 = 60`. {toml}`model.angle2` raises the first axis
above the horizontal, and {toml}`model.angle3` turns the tensor about it. All three
are in degrees, zero when left out, and `angle2` is refused outside $[-90, 90]$.
Each is a property of `[model]` like $K$, one value, per zone or a map. `K22`
takes a depth profile like $K$, an angle does not. The parameters reach `NPF` only
when they are written. A non-zero `angle2` or `angle3` turns XT3D on, because
MODFLOW 6 reads these two angles only under XT3D, and so does a `K22` whose axes
leave the connections of the mesh
({doc}`solvers/xt3d-on-irregular-disv-meshes`). The file is refused with
MODFLOW-NWT or Boussinesq, which would drop them.

```toml
[model]
K = "1e-4 m/s"
K22 = "1e-5 m/s"
angle1 = 30.0
angle2 = 20.0
```

(gwf-equation)=
## What the solvers solve

MODFLOW 6 and MODFLOW-NWT write Darcy's law and mass conservation for the head in
each cell, by control volumes, with one head per cell at its center
{cite:p}`harbaugh2005,langevin2017`; chapter 2 of {cite:t}`langevin2017` gives the
control-volume form. The derivation is not repeated here. Three pieces of it are
used by other pages of this site, so they are written once.

In a catchment the aquifer is mostly unconfined. The head can sit below the top of
a cell, and then the thickness that carries flow is the saturated thickness

$$
B(h) = \min\bigl(\max(h - z_\mathrm{bot},\ 0),\ H\bigr) .
$$ (eq-saturated-thickness)

For a cell $n$, the balance of one time step is

$$
\sum_{m \in \mathcal{N}(n)} G_{nm}\,(h_m - h_n)
+ \sum_{p} \Phi_{n,p}
= \frac{1}{\delta t}\Bigl[\,S_s\,a_n\,B_n\,(h_n - h_n^\mathrm{old})
+ S_y\,a_n\,(B_n - B_n^\mathrm{old})\Bigr] .
$$ (eq-cell-balance)

The left side is the water that enters the cell during the step: the exchange with
the neighbors and the stress packages. The right side is the change of the volume
stored. $h^\mathrm{old}$ is the head at the start of the step. This is the one
statement of the balance on the site; the solver pages refer to it. Between two
cells of a layer, the conductance joins the two half cells in series:

$$
\frac{1}{G_{nm}}
= \frac{c_{nm}}{K_n\,B_n\,w_{nm}}
+ \frac{c_{mn}}{K_m\,B_m\,w_{nm}} ,
$$ (eq-conductance)

with $w_{nm}$ the width of the shared face and $c_{nm}$ the distance from the
center of $n$ to that face. Under the Newton formulation, the series is built with
the full cell thicknesses and multiplied by the saturated fraction of the upstream
cell ({cite:p}`langevin2017`).

What HydroModPy sets:

- **Every cell is convertible.** `icelltype = 1` in the MODFLOW 6 `NPF` package,
  `iconvert = 1` in `STO`, `laytyp = 1` in the MODFLOW-NWT `UPW` package. The
  specific yield $S_y$ acts while the water table is inside the cell, and $S_s$
  above the top of a full cell.
- **No `CELL_AVERAGING` option.** The series average of the equation above is the
  MODFLOW 6 default.
- **Newton, with under-relaxation, by default** in MODFLOW 6
  ({toml}`solver.newton`, {toml}`solver.newton_under_relaxation`). MODFLOW-NWT is
  the Newton formulation of MODFLOW-2005 {cite:p}`niswonger2011`, on the same
  convertible layers and a structured grid. The options and the stopping tests are
  on {ref}`solvers-newton-ims`.
- **Voronoi faces bisect the centers.** That is the case the two-point form of
  {eq}`eq-conductance` needs. Elsewhere, the XT3D correction is on
  {doc}`solvers/xt3d-on-irregular-disv-meshes`.
- **The Boussinesq solver** writes the same balance on triangles. Its edge flux
  takes the harmonic mean of $K$ and the arithmetic mean of $B$ of the two cells,
  and its storage has no $S_s$. See {doc}`boussinesq`.

The smoothing of $B$ near the bottom of a cell is on {doc}`solvers`.

(gwf-time)=
## Time

The run is cut into stress periods of length $\Delta t$ by {toml}`run.step`, one
per forcing value ({doc}`forcing`), bounded by {toml}`run.start` and
{toml}`run.end`. Within a period the forcing is constant. Each period is cut into
{toml}`run.substeps` equal time steps $\delta t = \Delta t / n_\mathrm{sub}$, and
the time integration is the backward Euler scheme of {cite:p}`langevin2017`:
{eq}`eq-cell-balance` is written with the stress and the conductances at the end of
the step. The time step multiplier is 1, so the steps of a period are equal. The
one exception is {toml}`solver.ats` with {toml}`solver.ats_dtmin`: with it, MODFLOW
6 may cut a transient step further where the solver does not converge, never above
the step asked for.

The solver time step is a numerical choice: a period solved in one step differs
from the same period in several. {ref}`solvers-time` gives the size of that
difference on a test case.

{toml}`run.regime` picks the regime: unset, the run is transient when it has dates
and steady without them. A `steady` run is one steady period over the whole
`[run]` window, whatever step the file writes. In a `transient` run,
{toml}`run.first_period` (default `"steady"`) marks the first period as steady, in
the three solvers. In a steady period the right side of the balance is zero, the
storage plays no part, and the heads settle where the forcing of that period puts
them. In the code: `hydromodpy/time.py`.

(gwf-windows)=
### A long run in windows

A long transient run can be cut into windows with {toml}`run.chunk`, and
{doc}`../guides/build/long-transient-runs-in-windows` gives the commands. Each window is
a run of its own, and window $k$ starts from the final state of window $k-1$. A
window edge must fall on the end of a stress period, because a period cut in two
would be another problem than the one the run in one piece solves.

The state that passes from one window to the next is written in float64, so a chain
of windows reproduces the run in one piece. The starting heads of a computed start
(`steady` and `cycles` below) are those of the run in one piece, and they apply to
window 1 only. {toml}`model.initial.run` is the start of window 1.

(gwf-start)=
## The starting heads

The head at the start of the run, $h_0$, is declared in {toml}`model.initial`. Its
value is the same in every layer of a column.

| Written | $h_0$ |
|---|---|
| `at = "top"` (the default) | $z_\mathrm{top}$ |
| `at = "bottom"` | the bottom of the deepest layer |
| `head = v` | $v$, one head everywhere |
| `depth = v` | $z_\mathrm{top} - v$ |
| `steady` | the solution $h^\star$ of the steady problem under a constant recharge, see below |
| `cycles` | the state a cyclic run settles at, see below |
| `run = "name"` | the last head of a sealed run |

In every case, a cell on an imposed head (an ocean, a stream or a side boundary)
starts at that head. `at = "top"` is a full aquifer.

The solver does not read this table. The build turns it into one initial state of
the frozen `Model`, and the backend builds its start heads from that state.

**The equilibrium.** For `steady`, the code first solves an auxiliary steady
problem with the same solver, the same grid and the same properties. It starts
from the top, and its recharge is a constant: the rate of
{toml}`rate|model.initial.steady.rate`, or the time mean of the run, each period by
its length. The fixed heads and drains of that solve are their mean over the run,
or their first period ({toml}`boundaries|model.initial.steady.boundaries`). The
result is $h_0$:

$$
\nabla\!\cdot\!\bigl(K\,B(h^\star)\,\nabla h^\star\bigr) + \bar N + q_\mathrm{bc}(h^\star) = 0 ,
\qquad h_0 = h^\star ,
$$

where $\bar N$ is the constant recharge and $q_\mathrm{bc}$ the exchanges with the
boundaries per unit area.

**The settled cycle.** For `cycles`, the run repeats its own periods. Cycle
$c + 1$ starts from the heads where cycle $c$ ended, $h_\mathrm{end}^{(c)}$, and the
first cycle starts from `at = "top"` or from the steady solve
({toml}`start|model.initial.cycles.start`). The loop stops when

$$
\max_n \bigl|\,h^{(c+1)}_{\mathrm{end},n} - h^{(c)}_{\mathrm{end},n}\,\bigr| \le \varepsilon_h ,
$$ (eq-spinup)

with $\varepsilon_h$ the {toml}`tol_head|model.initial.cycles.tol_head`, or after
{toml}`max|model.initial.cycles.max` cycles. The maximum counts every cell, not the
mean. The mode `spinup` ({toml}`run.spinup`) plays the same loop over whole runs and
carries the lake stages too. It needs {toml}`run.first_period` set to `"transient"`.

```{eval-rst}
.. plot:: theory/figures/gwf_spinup.py
   :alt: Largest and mean change of the end-of-cycle heads against the cycle number, with the tolerance.
   :caption: The stopping test of :eq:`eq-spinup`, applied by ``cycles_settled`` to 200
      cells of which 10 drift slowly. Look at the two curves: the mean change falls under
      :math:`\varepsilon_h` at cycle 6, the largest change only at cycle 10, and
      the largest change decides. With the default of 4 cycles, this loop would stop
      before it settles.
```

**When the first period is steady.** With {toml}`run.first_period` at its default,
period 0 is solved as a steady state, and the heads above are only the first guess
of that solve. They change the convergence and not the state reached. To make the
run start from a state you choose, set it to `"transient"`. The mode `spinup` refuses a
steady first period, because every cycle would solve the same state again.

A run can also restart from the last step of an earlier run
({toml}`model.initial.run`), by its name, its id or its folder. That state replaces
$h_0$. A restart beside a `steady` or `cycles` start is refused, because the
computed start would replace the restart without a message. MODFLOW 6 is the only
solver that reads a restart or a cyclic start; the file is refused with another
solver. In the code: `hydromodpy/model/initial.py`.

(gwf-stress)=
## What enters and leaves

The stress terms $\Phi_{n,p}$ of the balance come from packages. Each one has its
page.

| Term | MODFLOW 6 package | Page |
|---|---|---|
| Recharge $N$ | `RCHA` | {doc}`forcing`, {doc}`soil-reservoir` |
| Evapotranspiration that the soil did not meet, or a negative recharge taken from the water table | `EVTA` | {doc}`soil-reservoir`, {doc}`forcing` |
| Drainage at the land surface | `DRN` | {doc}`exits` |
| Imposed heads: ocean, stream, sides | `CHD` | {doc}`exits` |
| Wells | `WEL` | {doc}`exits` |
| Stream reaches, lakes, flow barriers, water transfers | `SFR`, `LAK`, `HFB`, `MVR` | {doc}`exits` |

Recharge and injection are positive when water enters the aquifer, and a well with
a negative rate pumps. Where no boundary is declared, the edge of the domain
carries no flow. A boundary is on when its table is present: {toml}`model.boundaries`
for the fixed heads, {toml}`model.drain` for the surface drainage, and the tables of
`[model]` for wells, streams, lakes and barriers.

(gwf-limits)=
## Limits

- **Shallow and unconfined.** Every cell is convertible. The code is built for the
  saturated zone of a catchment, from the surface down to a substratum that you
  place. The thickness is chosen, not computed.
- **No unsaturated flow.** The code builds no `UZF` package. The water that reaches
  the water table is a recharge, given or computed by the daily soil store of
  {doc}`soil-reservoir`.
- **No density-dependent flow, no compaction, no delayed yield.** The code builds
  neither a `BUY` nor a `CSUB` package, and the specific yield releases its water
  at once.
- **Constant forcing, impervious edges.** The forcing is constant over a stress
  period. The bottom and the sides of the domain are impervious, except where a
  boundary is declared.
- **A bottom above the top is refused.** So is a bottom that equals it, and a
  raster that leaves one cell without a value.
- **Only layers by surfaces pinch out.** Shares give every cell the same proportions, so no
  layer reaches zero thickness, and the thickness cannot fall below $H_\mathrm{min}$ with a
  map rule. The base of a layer by surfaces is an input.
- **Boussinesq has one layer and no $S_s$.** It reads $K$ and $S_y$ only.
- **Newton and rewetting exclude each other** in MODFLOW 6.
- **A transient run with the soil reservoir refuses a steady first period.** The reservoir
  sends a daily recharge that is zero after a dry day, and a one-period steady
  state would start the run from a drained aquifer.
- **Each solver has its own boundaries.** What each solver supports is listed in
  {doc}`../reference/solvers`, and the file is refused when the solver cannot carry a
  boundary it declares.

(gwf-dupuit)=
### Where the one-layer reading stops

A model with one layer, and the Boussinesq solver always, are Dupuit by
construction: the flow is horizontal and the head does not vary with depth
{cite:p}`dupuit1863,brutsaert2005`. Over a flow path of length $L_h$ through a
saturated thickness $B$, the vertical head difference against the horizontal one
scales as $\beta\,(B / L_h)^2$, an order of magnitude without prefactor. With
$B = 30$ m and $\beta = 10$, that is 0.036 under hillslopes of 500 m and 0.9
under hillslopes of 100 m, where Dupuit no longer holds. Within about
$B\sqrt{\beta}$ of a stream (100 m here, one or two cells of a 75 m grid), the
flow converges and bends upwards. A one-layer model leaves that resistance to the
conductance of the drain or of the stream cell ({doc}`exits`).

The water table follows the topography, and the drains carry much of the outflow,
when the criterion of {cite:t}`haitjema2005subdued` exceeds 1. It compares the
recharge, times the squared distance between streams, with the conductivity, the
thickness and the largest rise of the land above the streams, and it assumes a uniform
recharge and thickness. Below 1, the drains act along the streams only.

HydroModPy has no seepage face below the top of a cell. The drains of the top
layer and the surface closures of the Boussinesq solver take the water at the cell
top, and a stream imposed as a head fixes the head of the whole cell. With more
than one layer ({toml}`model.layers`) and a ratio
{toml}`model.K_over_Kv`, MODFLOW 6 and MODFLOW-NWT carry one head per
layer, so the vertical resistance enters the solution. The code computes none of
these ratios and refuses no model for its aspect ratio. A depth factor
({eq}`eq-depth-factor`) shortens the effective thickness.

## See also

- {doc}`solvers`: what each solver adds to this problem, and how MODFLOW 6 and MODFLOW-NWT differ.
- {doc}`boussinesq`: the in-house solver in full.
- {doc}`mesh`: the cells the equation is discretized on.
