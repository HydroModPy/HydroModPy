# The solvers of the aquifer

HydroModPy integrates the groundwater flow equation with one of four flow solvers:
MODFLOW 6, MODFLOW-NWT, the in-house Boussinesq solver and the linear reservoir.
The solver runs when {toml}`solver.name` names it; a `[solver]` table that names
none takes the default, `modflow6`. This page says which packages and options
HydroModPy writes for each of them, how it sets the time steps, what happens to a
cell that dries, how the two MODFLOW solvers differ, and how a transport run hooks
onto a flow run. What each solver supports is listed in {doc}`../reference/solvers`.

:::{note}
**Scope.** The balance of a cell, {eq}`eq-cell-balance`, is on {doc}`groundwater-flow`. The
Boussinesq solver is on {doc}`boussinesq` and the XT3D terms on
{doc}`solvers/xt3d-on-irregular-disv-meshes`.
:::

(modflow-governing-equation)=
## Sources

The MODFLOW equations, packages and numerical methods are documented by the USGS. This page
does not repeat them. It says which options HydroModPy writes.

- MODFLOW 6 groundwater flow model: control-volume formulation, Newton-Raphson, storage and
  stress packages {cite:p}`langevin2017`.
- MODFLOW 6 framework and the IMS linear solver {cite:p}`hughes2017framework`.
- XT3D option of the `NPF` package {cite:p}`provost2017`.
- MODFLOW-NWT, the Newton formulation of MODFLOW-2005 {cite:p}`niswonger2011`, on the
  MODFLOW-2005 groundwater flow process {cite:p}`harbaugh2005`.
- MODFLOW 6 groundwater transport model {cite:p}`langevin2022gwt` and water mover package
  {cite:p}`morway2021mvr`.
- The [MODFLOW 6 input guide](https://modflow6.readthedocs.io/en/latest/mf6io.html) and the
  [MODFLOW-NWT guide](https://water.usgs.gov/ogw/modflow-nwt/MODFLOW-NWT-Guide/), for the
  definition of each package and option.

## The four solvers side by side

| | MODFLOW 6 | MODFLOW-NWT | Boussinesq | linear reservoir |
|---|---|---|---|---|
| {toml}`solver.name` | `modflow6` | `modflow_nwt` | `boussinesq` | `linear_reservoir` |
| Mesh ({toml}`mesh.engine`) | `regular`, `triangle`, `voronoi` | the `regular` engine only (DIS) | the `triangle` engine only | the `catchment` engine, one cell |
| Column | `layered_column`, layers of {toml}`model.layers` | same | `centre_column`, one layer | none |
| Time | backward Euler, equal steps in a period | backward Euler, equal steps in a period | backward Euler, `run.substeps` steps per transient period | exact on each piece of constant rate |
| Transport | GWT and PRT | MODPATH and MT3DMS | refused | refused |

The names in the first row are the keys of the `SOLVERS` registry. The traits of each solver,
generated from the code, are on {doc}`../reference/solvers`.

::::{dropdown} Notation of this page
Lengths are in meters and time is in seconds: the run is written in seconds whatever the
calendar of the file.

```{hmp-notation}
period step nsub ztop computational-top thickness top-layer-thickness k kz anisotropy ss sy
```
::::

(solvers-time)=
## Time steps

The solvers read the same time grid, built from {toml}`run`: each stress period has a length
$\Delta t$ set by {toml}`run.step` and holds every forcing constant. The two MODFLOW solvers
and Boussinesq cut it into {toml}`run.substeps` equal steps,
$\delta t = \Delta t / n_\mathrm{sub}$, with a step multiplier of 1: MODFLOW 6 in its
[`TDIS`](https://modflow6.readthedocs.io/en/latest/_mf6io/sim-tdis.html) package, MODFLOW-NWT
in `DIS`.

Equal steps are a choice with a test behind it. `tests/validation/test_time_steps.py` compares
a head step at the edge of an aquifer with its closed-form solution. Equal steps are more
accurate than steps that grow or shrink geometrically, and one step per period is about nine
times less accurate than ten steps. The same file runs a hillslope with a seasonal recharge,
where one step per month moves the monthly discharge by more than 10 % against thirty steps. So
a calibration on monthly discharge needs more than the default single step.

```{eval-rst}
.. plot:: theory/figures/solvers_substeps.py
   :alt: Head error at the end of a period against the number of steps, with two geometric partitions of ten steps.
   :caption: The column of ``tests/validation/test_time_steps.py`` in its linear form: a water
      table of 10 m, cells of 5 m, a head step of 0.1 m held for 12 h, with the backward Euler
      equations of this linear case. Ten steps that grow or shrink by 2 give the same error,
      about three times that of ten equal steps.
```

A period is steady or transient. With {toml}`run.regime` set to `"steady"`, every period is
steady. With `"transient"`, only the first period is steady, and only when
{toml}`run.first_period` is `"steady"`. With {toml}`solver.ats`, MODFLOW 6 adds
[adaptive time stepping](https://modflow6.readthedocs.io/en/latest/_mf6io/utl-ats.html) to the
transient periods: each period starts at the step above, ATS subdivides it only where the
solver cannot converge, never below {toml}`solver.ats_dtmin`, and never above that step.
Steady periods are left out. The starting heads are on {ref}`gwf-start`. In the code:
`hydromodpy/time.py`.

## The nonlinear solve

MODFLOW 6 and MODFLOW-NWT both write the balance {eq}`eq-cell-balance` for every active cell
and every step, and solve the nonlinear system by Newton-Raphson outer iterations, with a
linear solve inside each one {cite:p}`hughes2017framework,niswonger2011`. The tests that stop
the iteration and the percent discrepancy of the budget are the ones of the listing file,
defined in the sources above. They do not measure the same thing on the two solvers:
MODFLOW-NWT tests a norm of the residual over all cells, MODFLOW 6 a maximum over the cells of
the linear solve. What HydroModPy adds:

- The keys that set the tests are {toml}`solver.outer_dvclose`, {toml}`solver.inner_dvclose`,
  {toml}`solver.outer_maximum`, {toml}`solver.inner_maximum` and {toml}`solver.inner_rclose`
  for MODFLOW 6, and {toml}`solver.headtol`, {toml}`solver.fluxtol`, {toml}`solver.stoptol`
  and {toml}`solver.maxiterout` for MODFLOW-NWT. Heads are in m, flows in m³/s. When a key is
  unset, the value of the complexity preset applies, except the three keys of the damping
  ({ref}`solvers-newton-ims`).
- The run keeps the percent discrepancy of each step in the `mass_balance` table
  (`percent_error` of `hydromodpy/budget.py`, computed on the volume budget of the entire
  model and not from a package budget). A calibration rejects a trial whose worst step is above
  {toml}`calibration.max_budget_error` (in per cent).

## MODFLOW 6, package by package

The build assembles the FloPy simulation in this order. A package marked "if" is written only
when the model holds what feeds it. Each package name links its input-guide page.

| Package | Written |
|---|---|
| [TDIS](https://modflow6.readthedocs.io/en/latest/_mf6io/sim-tdis.html), [IMS](https://modflow6.readthedocs.io/en/latest/_mf6io/sln-ims.html), GWF (the Newton options), [DISV](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-disv.html), [IC](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-ic.html), [NPF](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-npf.html), [STO](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-sto.html), [RCHA](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-rcha.html), [OC](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-oc.html) | always |
| [ATS](https://modflow6.readthedocs.io/en/latest/_mf6io/utl-ats.html) | if {toml}`solver.ats` is true |
| [EVTA](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-evta.html) | if the model holds an evaporation |
| [DRN](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-drn.html) | if a drain is declared |
| [CHD](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-chd.html) | if a fixed head is declared |
| [GHB](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-ghb.html) | if a head with a conductance is declared |
| [WEL](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-wel.html) | if a well exists |
| [LAK](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-lak.html) | if a lake is declared |
| [HFB](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-hfb.html) | if a barrier exists |
| [SFR](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-sfr.html) | if a stream network is declared |
| [MVR](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-mvr.html) | if a transfer exists |

HydroModPy writes no UZF or RIV package. Three notes on the table.

- **Storage.** STO receives $S_y$ and $S_s$ and a steady or transient flag per period. The
  flags are written only where they change.
- **Recharge.** RCHA gets one rate per cell and per period: the recharge of the model, given
  in {toml}`model.recharge` or computed by the soil reservoir ({doc}`soil-reservoir`). The
  package also carries the layer array `IRCH`, set to the top active layer of each column,
  because MODFLOW 6 drops the flux of a pass-through top cell instead of moving it down.
- **Output.** OC saves the head at the last step of every stress period, or at every step with
  {toml}`solver.every_step`, and the budget at every step. The run store keeps one record per
  stress period: the head at its end, each flux as the mean of its steps weighted by their
  length.

### The grid

MODFLOW 6 reads the cells of the three engines as a DISV grid, through one code path.
A `regular` model is a DISV grid whose cells are the DEM pixels. The cells of the `voronoi`
engine are orthogonal to their connections, and the triangles of the `triangle` engine are not,
which turns XT3D on. The engine is {toml}`mesh.engine` and the layers are those of
{toml}`model.layers`. The mesh is the subject of {doc}`mesh`.

**The active cell of a column.** `idomain` is 1 for an active cell, 0 for an inactive one and
-1 for a vertical pass-through cell, and every test of activity reads it as above 0. The
packages that act on the surface of a column act on its top active cell, and not on the first
layer: the drains, the fixed heads, the surface of the evapotranspiration, the computational
top below, the lake footprint. A fixed head is written on active cells only.

(solvers-computational-top)=
**The computational top.** Under Newton, MODFLOW 6 builds the horizontal conductance from
the full thickness of the two cells times the saturation of the upstream cell, where
MODFLOW-NWT and MODFLOW-USG use the saturated thickness
([`GwfConductanceUtils.f90`](https://github.com/MODFLOW-ORG/modflow6/blob/6.8.2/src/Model/ModelUtilities/GwfConductanceUtils.f90),
[NPF](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-npf.html)) {cite:p}`langevin2017`.
Where the thickness $H$ changes from one cell to the next, the transmissivity is then too low
by about $\Delta H / (2H)$. The grid MODFLOW 6 reads therefore has a computational top
$z'_\mathrm{top} = z_\mathrm{top} + \max H_1 - H_1$, with $H_1$ the thickness of the top layer
under the ground: every cell of the top layer gets the same thickness. A thickness that is
the same everywhere gives $z_\mathrm{top}$ back, so no file changes then. The top moves only on
the columns whose top active cell is in the top layer and that are not under a lake: a column
with a pinched first layer keeps its interfaces. This is a numerical device of HydroModPy, not
a USGS practice. Every package elevation (drains, EVT, streambeds, lake banks, barriers, the
ocean), the initial heads and the run store keep the ground. In the code:
`hydromodpy/solvers/modflow6/packages.py` (`computational_top`).

With two layers or more, the raised top would also lengthen the path of the vertical flow,
because MODFLOW 6 takes the resistance between two layers from the thicknesses of the grid,
$A / C_v = b_1 / (2 K_{z,1}) + b_2 / (2 K_{z,2})$. The $K_z$ written for the top layer is therefore
multiplied by the raised thickness over the real one, which gives back the resistance of the
real layer. The run store keeps the $K_z$ of the model. The hand value is found on squares,
triangles and Voronoi cells, with XT3D and without it
(`tests/scenarios/test_vertical_flow_mf6.py`). A tilted tensor (`angle2` or `angle3`) is the
exception: XT3D also takes lateral flow from $K_z$ there, and no factor on $K_z$ alone is right.
It is written as it is, and the run warns when the thickness of the top layer varies. On a strip
under recharge tilted by 20 degrees with $K_z = K / 10$, the error on the heads was 8 % of
the head rise for a top layer read 3 times too thick, and 20 % for 7 times. One thickness for
the top layer removes it.

### Flow between cells, and XT3D

NPF receives $K$, $K_z$ and the convertible flag, and `K22` and the three angles when the model
declares them ({ref}`gwf-tensor`). With the two-point conductance {eq}`eq-conductance`, the
flux between two cells is exact only when the line between the centers is perpendicular to the
shared face and the conductivity is isotropic. XT3D adds the missing terms
{cite:p}`provost2017`. HydroModPy decides about it once per run; the rule and its trigger are
on {doc}`solvers/xt3d-on-irregular-disv-meshes`. XT3D makes the matrix non-symmetric, so a
`simple` IMS preset is promoted when needed ({ref}`solvers-newton-ims`). Two tensors need
XT3D for a consistent result, so HydroModPy turns it on: a tilted tensor (`angle2` or `angle3`
not zero), because MODFLOW 6 reads these two angles only under XT3D, and a `K22` different from
$K$ whose axes leave the connections of the mesh. A written {toml}`solver.xt3d` is obeyed, with a
warning when it is `false` and one of these two tensors is set.

### Evaporation, drains, lakes and streams

The laws, conductances and worked cells of these exits are on {doc}`exits`.

- **Evaporation.** EVTA receives the evaporation the model holds: the ETP the soil could not
  meet, or a negative recharge taken from the water table ({toml}`model.recharge`), with the
  layer array `IEVT` when the layers hold a pass-through cell.
- **Drains.** One drain row per cell of the `Drain` of the model, in its top active layer.
- **Lakes, streams and barriers.** LAK, SFR, MVR and HFB exist under MODFLOW 6 only. MVR is
  built last, because it names the packages it moves water between ({doc}`exits`).

### Imposed heads and wells

CHD imposes the head of the ocean, stream and side boundaries on their cells. MODFLOW 6 takes
one CHD package, so the supports are merged, and a cell claimed twice keeps the head of
precedence: the ocean, then the stream, then the side. WEL adds the rate of each well. Under
the Newton formulation the code sets `auto_flow_reduce` on WEL, so that a well that dewaters
its cell tapers its extraction instead of making the head oscillate across the threshold.

(solvers-newton-ims)=
### The solution: Newton and IMS

The code writes `NEWTON`, and adds `UNDER_RELAXATION` when
{toml}`solver.newton_under_relaxation` is true, the default. Newton is on by default
({toml}`solver.newton`), because every layer is convertible. The `UNDER_RELAXATION` of the
Newton option damps the head of a cell that Newton would push below its bottom. It is not the
under-relaxation of IMS, which adjusts the update factor of the outer iteration.

The code passes the closure criteria, the iteration limits and the optional
{toml}`solver.linear_acceleration`, {toml}`solver.under_relaxation`,
{toml}`solver.inner_rclose`, {toml}`solver.preconditioner_levels`,
{toml}`solver.preconditioner_drop_tolerance`, {toml}`solver.backtracking_number` and
{toml}`solver.reordering_method` to the IMS package. The IMS can renumber the cells before it
factorises, with reverse Cuthill-McKee (`rcm`) or minimum degree (`md`)
{cite:p}`hughes2017framework`; the default, `none`, keeps the numbering of the mesh. The
complexity, {toml}`solver.complexity`, defaults to `complex`. A configured `simple` complexity
is promoted to `complex` when XT3D is on, and to at least `moderate` under Newton, because
`simple` assumes a symmetric, well-conditioned matrix.

The `complex` preset of MODFLOW 6 also turns on a backtracking: when a Newton step makes the
residual larger, only a tenth of it is kept, then a hundredth. This blocks a catchment covered with
drains. When the water table reaches the ground, many drains open in the same outer iteration, the
residual rises before the next iteration brings it down, and each step is cut until the solve stops
at {toml}`solver.outer_maximum`. A small $S_y$ makes it frequent, because a wet month then lifts the
water table by several metres. So with Newton and this preset HydroModPy writes no backtracking, and
damps the cells that open and close with the DBD under-relaxation,
{toml}`solver.matrix_solver.relaxation_theta` 0.7 and
{toml}`solver.matrix_solver.relaxation_kappa` 0.1. On a catchment of 6794 cells over 132 months,
the 26 couples of $K$ and $S_y$ that failed converge, and the others take 5 to 9 times fewer outer
iterations, for heads within 0.03 mm. A value written in `[solver]` replaces each of these numbers.

One combination is refused:
{toml}`solver.newton` with {toml}`solver.rewet` stops the run with `[HMPY.E405]`, because
MODFLOW 6 forbids rewetting under the Newton formulation. In the code: `hydromodpy/solvers/modflow6/packages.py`.

## MODFLOW-NWT, package by package

MODFLOW-NWT runs as the `mfnwt` binary in a subprocess, on the packages written here.

| Package | Written |
|---|---|
| NWT: the Newton solver and its closure | always |
| DIS: the structured grid and the steps of {ref}`solvers-time` | always |
| BAS6: active cells (`ibound`), starting heads | always |
| UPW: $K$, $K_z$, $S_y$, $S_s$ with upstream weighting | always |
| RCH | if a recharge exists |
| EVT | if an evaporation exists |
| DRN | if a drain is declared |
| CHD | if a fixed head changes over time |
| WEL | if a well exists |
| OC: head and budget at every step | always |
| LMT: the link file MT3DMS reads | when {toml}`solver.link` asks for it |

The static ocean and side boundaries are not CHD rows. They are cells with a negative
`ibound` in BAS6, which imposes the starting head on them. Four things differ from MODFLOW 6.

- **The mesh must be the `regular` engine.** A project whose {toml}`mesh.engine` is another
  engine is refused when it is read. NWT builds the grid of the DEM pixels, or a coarser one
  given by {toml}`mesh.cell_size`.
- **The unconfined law is the upstream-weighted UPW package** {cite:p}`niswonger2011`, with a
  smoothing of the saturated thickness set by {toml}`solver.thickfact`.
- **EVT reads its surface and its extinction depth from the model** ({toml}`model.evapotranspiration`),
  with `nevtop` from {toml}`solver.nevtop` (3: the layer tops) and `ievt` from
  {toml}`solver.ievt`.
- **No lakes, streams, barriers or soil reservoir.** The trait rule below refuses the file.

In the code: `hydromodpy/solvers/modflow_nwt/flow.py`.

(solvers-wetting-drying)=
## Wetting and drying

A cell dries when the head falls to its bottom. Under Newton, MODFLOW 6 smooths the
saturated thickness near the bottom with a fraction of the thickness that it sets internally,
and HydroModPy has no key for it {cite:p}`langevin2017`. MODFLOW-NWT does the same in its
`SAT_THICK` function, with the fraction read from {toml}`solver.thickfact`
{cite:p}`niswonger2011`. The smoothing keeps the Newton step defined. It does not move the
water table. The solvers differ in what they do next.

| Case | What happens | Set by |
|---|---|---|
| MODFLOW 6, Newton | The cell stays in the equations. Conductance and storage go to zero smoothly, and `UNDER_RELAXATION` damps the head of a cell that Newton would push below its bottom. | {toml}`solver.newton`, {toml}`solver.newton_under_relaxation` |
| MODFLOW 6, standard formulation with rewet | The cell is rewetted by the NPF rewet test. Newton must be off. | {toml}`solver.rewet`, {toml}`solver.rewet_wetfct`, {toml}`solver.rewet_iwetit`, {toml}`solver.rewet_ihdwet`, {toml}`solver.rewet_wetdry` |
| MODFLOW-NWT | The cell stays in the equations. A dry cell is written with the dry-head value, which the run, its observations and its steps read as a missing value. A cell dry at the end of a `steady` start begins the run at its bottom. | {toml}`solver.iphdry`, {toml}`solver.hdry` |
| Boussinesq | The saturated thickness is bounded between zero and the cell thickness, without smoothing ({eq}`eq-saturated-thickness`). | the runtime, see {doc}`boussinesq` |

Rewetting is off unless {toml}`solver.rewet` is true. When it is on, the NPF package gets
`WETFCT`, `IWETIT`, `IHDWET` and `WETDRY` from the `rewet_*` keys.

(solvers-mf6-vs-nwt)=
## MODFLOW 6 against MODFLOW-NWT

The same project runs on either: {toml}`solver.name` picks the flow solver. This page ranks
neither solver.

| Topic | MODFLOW-NWT | MODFLOW 6 |
|---|---|---|
| Newton | always | {toml}`solver.newton` |
| Dry cells | no rewetting | rewetting off, refused with Newton |
| Layering | {toml}`model.layers`, shares or surfaces with `keep_min_thickness` | {toml}`model.layers`, shares or surfaces, with `pass_through` cells |
| Non-orthogonal flux | not available | `XT3D`, automatic on irregular meshes and off-axis tensors |
| Conductivity tensor | refused | `K22` and the angles |
| Output | head and budget at every step, stored per period | head at the last step (every step with {toml}`solver.every_step`), budget at every step, stored per period |
| Streams, lakes, barriers | refused | `SFR`, `LAK`, `HFB`, `MVR` |
| Restart, cyclic spin-up | refused | supported |

The vertical conductivity is a ratio on both, $K_z = K / \beta$, with $\beta$ the
{toml}`model.K_over_Kv`; a declared {toml}`model.Kv` replaces the ratio. MODFLOW-NWT writes
`layvka` so that `vka` is read as a conductivity.

**Sources and sinks.** Recharge, wells, drains and fixed heads are the same quantities in
both. One point differs: the evaporation of the model drives `EVT` in MODFLOW-NWT, and
`EVTA` in MODFLOW 6, which writes none when the model holds none.

**Comparing the two.** To compare the solvers, set the head test to the same value on both
sides ({toml}`solver.headtol` against {toml}`solver.outer_dvclose`): the residual tests do not
measure the same thing. {doc}`validation` lists the cases that run both solvers against the
same closed-form solution. Where the cell thickness changes from one cell to the next, the
{ref}`computational top <solvers-computational-top>` brings MODFLOW 6 back to MODFLOW-NWT.

## The Boussinesq solver

The in-house solver writes one residual per triangle of the `triangle` engine. Its time steps,
its engine and its surface closure ({toml}`solver.engine`, {toml}`solver.surface`) are on
{doc}`boussinesq`. It builds recharge, wells, imposed heads and
top drainage, and refuses the rest. Its flux between two cells uses the two cell centers
only: on triangles far from equilateral it is not consistent, and the patch test of
{doc}`validation` shows the error that refinement does not remove. Its equations and
closures are on {doc}`boussinesq`.

## The linear reservoir

The fourth solver replaces the grid of the aquifer with one state: the depth of water on the
catchment. It integrates `ds/dt = R - s/tau` exactly on every piece of constant rate the run
carries, where `R` is the recharge of the run and `tau` the {toml}`solver.time_constant`.
It starts in equilibrium with the mean recharge, so {toml}`model.initial.head` and `depth` are
refused. When every period is steady, each one holds the depth of its mean recharge, and no water
is stored between two of them.
One discharge and one reservoir storage leave the solve for every period, at the station of
the whole catchment, and the budget rows close the mass by construction. It runs on the
`catchment` mesh engine, which meshes the delineated catchment as one cell.
A loaded recharge record is integrated on its own steps. When a script changes the recharge of
the `Model`, the period values of the `Model` are integrated instead.

(solvers-transport-coupling)=
## Transport coupling

A transport runs after the flow it follows, as one table per solute or particle set in
{toml}`transport`. Each transport module declares what it follows in `REQUIRES`: the flow
solver of its family and the fields of that solver. A project that pairs a transport with
another flow solver is refused when it is read, before anything is solved.

| {toml}`transport` solver | Follows the flow | What it does |
|---|---|---|
| `modflow6_gwt` | `modflow6` | concentration in the flow field |
| `modflow6_prt` | `modflow6` | particle tracking, MODFLOW 6 PRT |
| `modpath` | `modflow_nwt` | particle tracking, MODPATH 6 |
| `mt3dms` | `modflow_nwt` | concentration, MT3DMS |

A transport reads the `Model` the flow was built from, its own options class and the work
folder of the flow. It never reads the run store during the solve.

### MODFLOW 6 GWT

The GWT model {cite:p}`langevin2022gwt` sits in one simulation with the flow, coupled by a
`GWF6-GWT6` exchange. The transport has its own IMS with `BICGSTAB`, because advection makes
the matrix non-symmetric. The model holds

- advection with the scheme of {toml}`scheme|transport.<name>.scheme`;
- dispersion only when {toml}`disp_long|transport.<name>.disp_long` or
  {toml}`diffusion|transport.<name>.diffusion` is above zero;
- the mobile storage with {toml}`porosity|transport.<name>.porosity`;
- decay of order zero or one, from {toml}`react_order|transport.<name>.react_order`
  and {toml}`decay_rate|transport.<name>.decay_rate`.

Only the recharge brings the solute in, at the concentration
{toml}`recharge_concentration|transport.<name>.recharge_concentration` gives for
each stress period. Fixed heads, general heads and injection wells bring water in at concentration zero.

### MODFLOW 6 particle tracking

`modflow6_prt` couples a [PRT](https://modflow6.readthedocs.io/en/latest/_mf6io/prt-nam.html)
model to the same flow by a `GWF6-PRT6` exchange. The particles are released once, at the
start of the run.

The recharge enters by the top face of its cell, and the drains and the evaporation leave by it
(`IFLOWFACE = -1`), so a particle that reaches a seepage face leaves with the water. MODPATH takes
the same terms at the same face. The mean travel time from the water table of a steady aquifer,
weighted by the recharge, is then $n V / Q$, with $V$ the saturated volume, $n$ the porosity and
$Q$ the recharge flow. A small drained hillslope gives this value within 2 % when the particles
start at the top of their cell, with {toml}`local_z|transport.<name>.local_z` at 1. The default is
the middle of the cell. It gives 1.1 to 1.2 times this value on the hillslope and 1.01 times on
example 11.

Without the face, PRT spreads a drain inside its cell and lets the particle pass under it: the
same hillslope gives 3 times this value on 40 cells and 18 times on 160 cells. A well, a river
reach and a lake still take their water inside the cell.

### MODFLOW-NWT: MODPATH and MT3DMS

MODPATH follows particles forward or backward in the heads and the budget of the NWT run. A
forward particle starts at the water table.

MT3DMS reads the link file that the LMT package of the flow writes, at the path
{toml}`solver.link`.

## Assumptions

- Flow is saturated, in one phase, and the head is the only unknown. Water above the water
  table is not modeled: the code writes no UZF package, and the soil reservoir of
  {doc}`soil-reservoir` is a separate daily model that hands a recharge to the solver.
- Every layer is convertible: it can be confined or unconfined from one step to the next.
- The horizontal conductivity is isotropic, unless the model declares `K22` or the angles under
  MODFLOW 6. The vertical one is the horizontal one divided by one ratio for the whole model,
  or a per-cell $K_z$ property.

## Limits

The matrix of what each solver declares is generated on {doc}`../reference/solvers`. Two
rules give most of the refusals. Each flow solver lists in `SUPPORTS` the traits of the model
it honours, and a project is refused when it is read if it uses a trait that the solver of the
run leaves out: the message names the key, the solver chosen and the solvers that honour the
trait. `solve` checks the built model too, so a script that gives a model with a lake, a barrier
or a boundary of another class to a solver that does not read it is refused as well. And the solver must read the mesh engine the project names (`solver_reads_the_mesh`).
The refusals are these.

- **Mesh.** MODFLOW 6 reads the `regular`, `triangle` and `voronoi`
  engines, MODFLOW-NWT the `regular` engine, Boussinesq the
  `triangle` engine and the reservoir the `catchment` engine. A project that pairs a solver
  with another engine is refused when it is read.
- **Lakes, streams and barriers.** They need MODFLOW 6. With {toml}`solver.name` at
  `modflow_nwt`, the file is refused when it is read if it declares a stream network, a lake or
  flow barriers, or a head with a conductance. A fixed head on named cells, such as the river cells, is a boundary that the
  three grid solvers read.
- **Layers and tensor.** MODFLOW-NWT has no pass-through cell: `pass_through` is refused when
  the file is read. `K22` and the angles need MODFLOW 6, and the file is refused with
  MODFLOW-NWT or Boussinesq. An `angle2` outside $[-90, 90]$ degrees and an angle with a depth
  profile are refused. Boussinesq solves one layer and refuses more than one layer and the
  `surfaces` mode.
- **Soil reservoir.** {toml}`model.soil` is refused with every solver that does not list the
  `soil` trait, which is MODFLOW 6 alone today.
- **Transport.** A transport follows the flow solvers its `REQUIRES` names, and is refused
  when {toml}`solver.name` names another flow solver, or when the flow writes none of the
  fields the transport reads (`connection_flow`).
- **Restart and cyclic spin-up.** {toml}`model.initial.run` and `cycles` need MODFLOW 6, the
  only solver that lists the two traits. A restart beside a `steady` or `cycles` start is
  refused for every solver.
- **Windows.** {toml}`run.chunk` is refused under a steady run, a spin-up, a transport, and a
  forcing set by a function, because window 2 starts from the final state of window 1.
- **Newton.** Newton with rewet is refused ({ref}`solvers-newton-ims`).
- **Not represented.** The code writes no unsaturated-zone package (UZF), no
  variable-density package (BUY), no subsidence package (CSUB), and no GHB or RIV package.

## See also

- {doc}`groundwater-flow`: the balance of a cell.
- {doc}`boussinesq`: the full Boussinesq theory.
- {doc}`exits`: drains, streams and lakes as exits of the aquifer.
- {doc}`validation`: the checks against reference solutions.
- {doc}`../reference/solvers`: the solvers and what each supports.
