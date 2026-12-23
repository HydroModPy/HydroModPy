# Lakes and reservoirs

A lake is a boundary package laid on the aquifer grid. Its cells are made
inactive in their top layers, and the LAK package of MODFLOW 6 holds the storage
and the exchange through connections it builds itself. The stage is a result.
A lake is a {toml}`model.lakes` table, and its footprint comes from `[data.lake_geometry]`.

::::{dropdown} Notation of this page
```{hmp-notation}
head area-catchment cell lake-stage lake-table lake-leakance lake-connection
```
::::

(lakes-balance)=
## The balance

The LAK package of MODFLOW 6 solves a water balance of the lake: the stage
$s_L$ is the unknown, and the volume $V_L$ and the surface area $A_L$ are looked
up in the stage-volume-area table of the lake. The lake gains rain, runoff and
managed inflow, loses evaporation, withdrawal and outlet discharge, and exchanges
with the aquifer through its connections
([input guide](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-lak.html),
{cite:p}`langevin2017`, chapter 7). The outlets go to the outside, to another
lake or to the mover ({doc}`streams-and-mover`).

The table comes from `[data.lake_abacus]`. HydroModPy checks it before MODFLOW 6 sees it. The
table has at least two rows. The stage increases strictly, the volume increases strictly with
it, the surface area does not decrease, and no volume or area is negative.

(lakes-connections)=
## The connections

MODFLOW 6 gives each connection the conductance of the bed and the aquifer in
series, $C^\mathrm{lak}_c$, from the leakance $\lambda_b$
({toml}`model.lakes.<name>.bed_leakance`) and the contact area. A leakance of zero seals the bed. HydroModPy builds two kinds of connection for
each lake column:

- one vertical connection to the first active cell under the occupied layers:
  the leakage towards the aquifer, through the vertical conductivity;
- one horizontal connection across every edge shared with a neighbor column that
  is not a lake column, for each active cell of that column that faces the lake
  water, whatever its layer: the bank seepage, through the horizontal
  conductivity. Its width is the length of the shared edge, its length the
  distance from the neighbor center to the edge, and its elevations those of the
  neighbor cell clipped to the water of the lake column, between its bed and its
  top. A band thinner than 1 mm is dropped. {toml}`model.lakes.<name>.occupied_layers` sets the
  number of top layers the lake takes.

This number counts the pass-through cells of a pinched stack
({ref}`mesh-layer-surfaces`). A pass-through cell has no thickness, so a lake whose
occupied layer is pinched out holds no water inside the stack in that column. It
leaks through its bed into the first active cell below, and the build logs these
columns. A column with no active cell under the lake is refused, and the message names the lake
and the ways out: fewer occupied layers, a smaller `min_thickness` of the layers under the
lake, or {toml}`model.layers.pinch_out` at `"keep_min_thickness"`.

So a neighbor whose layer is pinched, or a sloping stack, gets bank connections on
every cell that faces the water. On a lake of 20 columns with layers that follow the
terrain, the bank rows go from 14 to 27 and the exchange with the aquifer rises by
1.6 %. On a flat stack the rule gives one row per occupied layer and per shared edge.

A cutoff wall ({toml}`model.lakes.<name>.cutoff_wall`) lies on the lake shore: the part of its
trace facing the lake moves onto the shore within
{toml}`snap_tolerance|model.lakes.<name>.cutoff_wall.snap_tolerance`, so no cell sits between
the reservoir and the wall. It seals the horizontal connections across the faces it bars, the
faces that carry its HFB rows below the bed. On the `triangle` and `voronoi` engines these are
the faces the mesh lays on the wall, wings included ({toml}`mesh.families.barriers`). On the
`regular` grid they are the staircase of faces around the lake cells and across the wall line.

(lakes-footprint)=
## Two ways to hold the footprint

In the fixed-area mode, the footprint cells are inactive and the table alone gives the storage.
In the active-shore mode, {toml}`dynamic_area|model.lakes.<name>.bed.dynamic_area`, the bed
cells stay active with the carved bathymetry as their top. A cell exchanges with the lake while
it is under water, and recharges as land when the shore falls below its bed. The drain rows of
those cells are removed: a drain there would send the leakage of the lake straight back to the
streams, through the aquifer, the drain and the mover, and the exchange would recirculate.

When the bed is carved on a stack with pass-through cells, the cap above the bed
keeps its pass-through cells, and the lake mask closes them. Below the bed a
pass-through cell stays flat, so the first active cell has its top on the carved
bed. A column with no cell left under its top layer that is not a pass-through
cell is refused. In the active-shore mode the vertical connection goes to the top
active cell of the column.

(lakes-forcing)=
## What falls on the lake

The rain and the evaporation of a lake are the catchment means of the loaded precipitation and
potential evapotranspiration, unless the lake declares its own. The runoff is the catchment
runoff rate times the area of the catchment without the lakes. It reaches the lake directly
only when no stream network routes the runoff. Otherwise it arrives through the reaches and the
mover ({doc}`../forcing`). A declared forcing wins over these defaults.

With {toml}`model.lakes.<name>.bed.exposed_band_runoff`, an active-shore lake also receives the
runoff of its own emerged bed. At each step, the cells whose bed stands at or above the stage
shed the overland runoff rate of the catchment times their area to the pool. The rain on the
open water is the rainfall of the lake and the rest of the catchment is counted apart, so
nothing is counted twice. The stage changes during the run, so libmf6 sets this term at each
step: the run needs {toml}`solver.runner` at `"api"`, the default, and a catchment runoff
(`[data.runoff]` or a soil).

The managed inflow and the withdrawal are set to zero in the steady periods. A steady period
has no storage term, and a managed flux that does not balance the natural budget has no
equilibrium stage, so the solve would diverge.

By default the stage is free from the first period. With
{toml}`steady_stage_hold|model.lakes.<name>.steady_stage_hold`, and a run that starts with a
steady period, the stage is held at {toml}`model.lakes.<name>.initial_stage` through the
steady warm-up (LAK status constant) and freed on the first transient period. A managed
reservoir whose observed level is far from the natural equilibrium then keeps that level, and
the aquifer settles around it.

The package takes one smoothing depth for the wet and dry transition of the lake edge,
{toml}`model.lakes.<name>.surface_depression`: the largest declared among the lakes, 0.1 m when
none is.

(lakes-exchange)=
## The exchange with the aquifer

The series `aquifer_to_lake` of a run, and its part through the bed, come from the rows of the
lake package in the cell-by-cell budget. The `lak` observations of MODFLOW 6 are not used for
them, because they count too much inflow through a side connection that stands above the stage
([MODFLOW 6 issue 3323](https://github.com/MODFLOW-ORG/modflow6/issues/3323)).

(lakes-implicit)=
## Solving the stage with the heads

By default MODFLOW 6 solves the heads and the lake stages by turns. With
{toml}`solver.lak_implicit`, the stage of each lake enters the matrix of the heads (the option
IMPLICIT of the LAK package, MODFLOW 6.8). The matrix is then not symmetric, so the run needs
the BICGSTAB linear solver and refuses CG, which is also the choice of the `SIMPLE` preset.
Each lake needs at least one connection to the aquifer. The heads of a perched lake are safer
with {toml}`solver.newton`.

The results are those of the default. On the Cheze valley the stages agree within 2e-6 m. The
gain depends on what holds the lake. A small lake converges in four times fewer outer
iterations (280 and 68 on one test case). A lake held by its outlet needs as many, and each one
costs more (258 and 260 on the Cheze valley, 1.4 s and 1.9 s in MODFLOW). So the solution by
turns stays the default.

```toml
[data]
lake_geometry = "lakes.shp"
lake_abacus = "abacus.csv"
runoff = "sim2"

[model.lakes.cheze]
bed_leakance = 1e-7
initial_stage = 85.0
bed = { dynamic_area = true, exposed_band_runoff = true }
outlets = [{ type = "weir", crest = 86.0, width = 20.0 }]

[solver]
lak_implicit = true
```

(lakes-mask)=
## The mask on the other packages

The lake cells carry no recharge and no aquifer evapotranspiration, except a bed
cell of an active-shore lake once the shore has fallen below it: the lake takes its
own rain and evaporates through LAK. Without the mask, MODFLOW 6 would
hand the recharge of an inactive lake cell to the first active cell below it, and
the rain would be counted twice ({doc}`drains-and-et`).

## Limits

- **A lake has one stage.** The volume and the surface area follow the table, and the lake
  exchanges with the cells under and beside its footprint, and with no other.
- **A lake needs MODFLOW 6.** A file that declares one with another solver is refused.
- **A lake in soil mode needs a stream network.** A lake without a network that routes the
  drainage is refused when the soil reservoir is declared, because the water that seeps out of
  the ground reaches the lake only through the streams.
- **The active-shore mode is harder for the solver.** Many cells change between wet and dry at
  once. A larger {toml}`model.lakes.<name>.surface_depression` helps, and blurs the shoreline.
