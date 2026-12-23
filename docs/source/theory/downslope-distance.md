# Downslope distance between two networks

A mapped stream network and a simulated one rarely coincide. This page defines
how far apart they are, measured along the paths the water takes, and the
criterion built on that distance, the method of {cite:t}`abherve2023`. It
answers one question. Given a model that makes a network of streams and a map
that draws another, how long is the walk downslope from one to the other, in
each direction, and at which value of the calibrated ratio do the two walks
balance?

How a model makes streams in plain words is on
{doc}`../results/stream-network`. A calibration reads this distance through a
target of kind `network`, one {toml}`[calibration.targets.<name>]|calibration.targets`
table per comparison, whose
{toml}`observed|calibration.targets.<name>.observed` names the mapped lines.

:::{note}
**Scope.** The page covers the distances, the criterion, what it identifies, and
how the mapped network is drawn on the mesh. The simulated network itself, from
the release flux to the flowing cells, is on {doc}`exits/simulated-network`. The
search that moves a parameter until the criterion reaches zero is described only
where it shapes the criterion.
:::

::::{dropdown} Notation of this page
Every cell $n$ has a center $x_n$ and an area $a_n$. A distance is a length in
meters along cell-to-cell links, center to center. Sets of cells are written with
capital letters.

```{hmp-notation}
satthick satthick-mean k transmissivity recharge-mean cell cell-area flood-step receiver
routing-neighbours drain-conductance drain-bed drain-elevation release-flux seep-ratio
sources simulated-network descent dso dos jsigned jgap doptim hobs roptim validity lcap
alpha-closure k-over-r t-over-r mapped-network distance-to-set edge-length drained-area
outlet scored-catchment water-bodies weight unreachable position-accuracy snap-radius
head-area
```
::::

(downslope-graph)=
## The graph the distances follow

A distance follows a flow path, and a flow path exists only where the
depressions are resolved. The code floods the model top on the mesh with the
priority flood of {doc}`exits/routing-on-the-mesh`, {eq}`eq-flood`, seeded on
the border of the active domain, and reads the receivers $r(n)$ of
{eq}`eq-receiver` on the flooded copy. The edge length $\ell(n)$ is the distance
from the center of $n$ to the center of $r(n)$.

The flood is seeded on the whole border, where water leaves the model, not on
the outlet alone: sealing one outlet would fill a valley of the buffer up to a
col of the divide. The criterion does not read the descent $D$ the build stores
({ref}`routing-criterion-graph`). The map is never burned into the surface: an
observation never enters the routing surface or the model top.

(downslope-distance-to-set)=
## 1. The downslope distance to a set

For a target set $T$, the distance from a cell to $T$ is the length of its
descent down to the first cell of $T$:

$$
d_T(n) =
\begin{cases}
0 & n \in T, \\
\ell(n) + d_T\bigl(r(n)\bigr) & n \notin T,\ r(n) \text{ exists}, \\
+\infty & n \notin T,\ r(n) \text{ does not exist.}
\end{cases}
$$ (eq-downslope-distance)

With one receiver per cell, exactly one descending path leaves a cell, so there
is no shortest path to search for. The distance is not a Euclidean nearest
distance: a source fifty meters from a stream but across a divide is far away
downslope. And it is not symmetric: $d_{\mathcal{O}}$ on the simulated cells and
$d_{\mathcal{S}}$ on the mapped cells differ, which is what lets one cost weigh an
excess of simulated stream against a missing one. An empty target gives
$+\infty$ everywhere and does not raise: an empty simulated network is the
legitimate end of a search interval.

```{eval-rst}
.. plot:: theory/figures/downslope_toy_grid.py
   :alt: Two copies of an 8 by 8 grid with receiver arrows. Squares mark the mapped network along the valley, dots the simulated network, which stops halfway up and adds two hillside cells. Numbers give the distance of each cell to the other network.

   Two networks on an 8 by 8 grid of 10 m cells, with the receivers of the
   flooded top. Left: from each simulated cell down to the map, the two hillside
   cells walk 42 m. Right: from each mapped cell down to the simulated network,
   the three upper cells walk 10, 20 and 30 m. The two means differ, and so do
   the cells that carry them. Every number is computed by the code.
```

(downslope-catchment)=
## 2. The outlet, the catchment and the saturation length

The outlet $o$ closes the catchment, usually at the gauging station. With
$A_d(n) = a_n + \sum_{m : r(m) = n} A_d(m)$ the area drained through $n$, the
outlet is the most drained cell within two neighbor rings of the cell nearest
to the pour point the catchment was delineated from (two cells is the
`SnapPourPoints` distance of the paper, read on the mesh). Without a pour point,
the most drained cell of the delineated polygon closes the catchment, and without
the polygon the largest basin of the mesh does.

The catchment scored, and the longest descent in it, are read on the same graph:

$$
\Omega_o = \{\, n : d_{\{o\}}(n) < \infty \,\}, \qquad
L_{cap} = \max_{n \in \Omega_o} d_{\{o\}}(n) .
$$ (eq-catchment)

The delineated polygon builds the domain and places the outlet; it is not the
support. Their symmetric difference over the area of the polygon, the outline the
mesh followed when it followed one, is the catchment mismatch. A wrong outlet
closes the basin on a wrong branch, and this number shows it. Above
{toml}`max_catchment_mismatch|calibration.targets.<name>.max_catchment_mismatch`,
5 per cent by default, the target is refused before the first solve, and `false`
removes the check. On the Nançon the gap is 0.2 per cent on the default grid of
27 004 cells, 4.2, 3.0, 2.1 and 4.2 per cent on grids of 45, 60, 80 and 120 cells
a side, and 0.2 per cent on a Voronoi mesh of 100 m that follows the smoothed
outline. It passes 5 per cent on the grid of 30 cells a side (9.4), on a Voronoi
mesh of 400 m (6.6) and on a Voronoi mesh of 200 m (11.2), where the outlet closes
on another branch. $L_{cap}$ is
static: it is the value an unreachable cell takes in the means
({ref}`downslope-means`).

(downslope-networks)=
## 3. The two networks on the cells

**The simulated network** $\mathcal{S}$ is the downstream closure of the
sources $\Sigma$, the cells whose release flux exceeds a share of their own
recharge, {eq}`eq-sources`. The release flux is the union of
{eq}`eq-release-flux`, the same union for the criterion and for the stored
field. A steady run has one state.
A transient run is read on the state that
{toml}`state|calibration.targets.<name>.state` names, and `auto` takes the maximal
yearly extent when the release holds complete calendar years.

**The mapped network** $\mathcal{O}$ is a set of lines, drawn on the cells by
one of three rules chosen by
{toml}`drawn_by|calibration.targets.<name>.drawn_by`. It is first cut to the
delineated catchment
({toml}`clip_to_catchment|calibration.targets.<name>.clip_to_catchment`).

*Heads* keeps only where the map says a stream starts, and lets the
receiver graph draw the rest: the path a ditch gave a mapped line is something a
model on a DEM cannot reproduce, and drawn cell by cell it would count as error.
The radius $r_s$ is {toml}`heads_radius|calibration.targets.<name>.heads_radius`
and $A_{d,\min}$ is {toml}`heads_min_area|calibration.targets.<name>.heads_min_area`.

1. The lines are merged between junctions and free ends. A free end on the outline
   the map was cut along was made by the cut: the stream goes on beyond it, so it is no head.
2. A free end is a head when the largest drained area within the radius $r_s$ of
   it does not exceed the same quantity at the other end of its reach. The
   drained area decides, never the direction the line was drawn in.
3. A head lands on the nearest active cell within $r_s$ that drains at least
   $A_{d,\min}$, or is lost. The score counts the lost heads and the run says so, because
   the reach under a lost head is not drawn and $K$ then reads too high.
4. From each landing cell, the trace follows the receivers until the descent ends
   or meets a traced cell.
5. The cell under each dam is traced as a head, because the stream starts again there and
   its line has no free end.

The traced map is connected to the outlet by construction.

```{eval-rst}
.. plot:: theory/figures/downslope_heads.py
   :alt: A toy valley with three mapped lines running beside the talweg. Two upstream free ends are kept as heads with their snap radius; the downstream free end is rejected. The drawn map follows the talweg from the two landing cells to the outlet.

   The heads rule on a toy valley of 25 m cells, from one call of
   ``trace_from_heads``. The two upstream free ends drain less than the
   confluence and are kept; the downstream end drains more and is not a head.
   The drawn map follows the descent of the model, not the line.
```

*Crossing*, the default, draws the map as the data gives it. It keeps a cell when
a mapped line crosses the segment joining the centers of two cells that share an
edge: on a structured grid, the cell medians, which is what the WhiteboxTools tool
`VectorLinesToRaster` of the paper tests. The map is one cell wide, like the
simulated network. A reach that crosses no segment marks the cell holding its
midpoint instead. This is the rule for a map that is not a tree: canals, braids,
polders, karst.

*Touch* keeps every cell a line touches, corners included. Each diagonal step of
the map then gains the two cells that share the corner, so a model that
reproduces the map exactly is pulled towards a smaller K.

(downslope-supports)=
## 4. The supports and the targets

The means are taken over the catchment, without the water bodies $\mathcal{E}$:

$$
\Omega_o^\ast = \Omega_o \setminus \mathcal{E}, \qquad
\mathcal{S}^\ast = \mathcal{S} \cap \Omega_o^\ast, \qquad
\mathcal{O}^\ast = \mathcal{O} \cap \Omega_o^\ast .
$$ (eq-supports)

- $\mathcal{S}$ is closed downslope, $\mathcal{O}$ is taken as drawn: closing the
  map would build observation out of the DEM.
- The target of $D_{so}$ is $T_{so} = \mathcal{O} \cup \mathcal{E} \cup \{o\}$.
  The outlet is added because mapped lines may stop short of it.
- The target of $D_{os}$ is $T_{os} = \mathcal{S}$.
- Water bodies stay in the graph and leave both supports: a lake cell in a
  support would add one zero per cell and move the root with the size of the
  lake.

The supports split the cells into three classes, published per trial:
`n_valid` ($\mathcal{S}^\ast \cap \mathcal{O}$, simulated where the map has a
stream), `n_excess` ($\mathcal{S}^\ast \setminus \mathcal{O}$, simulated where it
has none) and `n_missing` ($\mathcal{O}^\ast \setminus \mathcal{S}$, mapped where
the model makes none).

The graph is not cut to $\Omega_o$, the supports are: on a buffered domain many
cells drain out of the basin and never meet the map.

(downslope-means)=
## 5. The two mean distances

Write $\hat d_T(n)$ for the distance in which an unreachable cell takes the
value $L_{cap}$. An unreachable cell is never dropped and never counted as
infinite: $+\infty$ would make the mean infinite, and dropping it would move the
support with the parameter. With $\mu(n)$ the weight of a cell,

$$
D_{so} = \frac{\sum_{n \in \mathcal{S}^\ast} \mu(n)\, \hat d_{T_{so}}(n)}{\sum_{n \in \mathcal{S}^\ast} \mu(n)},
\qquad
D_{os} = \frac{\sum_{n \in \mathcal{O}^\ast} \mu(n)\, \hat d_{T_{os}}(n)}{\sum_{n \in \mathcal{O}^\ast} \mu(n)} .
$$ (eq-means)

With $\mu = 1$, each cell has one vote, as in the paper; with $\mu = a_n$ the
mean is weighted by area, which matters on a mesh refined along the streams.
One pair is computed at each trial, and
{toml}`weighting|calibration.targets.<name>.weighting` selects the one the
criterion reads.

$D_{so}$ large means a simulated network spilling far from the mapped one, an
excess. $D_{os}$ large means a simulated network that never grew to the mapped
one, a deficit. At a balanced point most distances are zero, so the means are
carried by a few cells: they are tail statistics.

The unreachable shares $f_{so}$ and $f_{os}$ are reported on both sides, and neither
refuses a trial. $f_{so}$ is zero by construction: the target of $D_{so}$
holds the outlet, and every cell of the catchment reaches the outlet. The target of $f_{os}$
is the simulated network the calibration moves: at a high conductivity it retracts
into the talwegs, and mapped cells legitimately have nothing left to descend into.
`frac_outlet_terminated` is the share of the simulated support whose descent meets
the target only at the sealed outlet. It says how much of $D_{so}$ rests on that one
cell, and a network in excess legitimately gives a large share, so it bounds nothing.

(downslope-criterion)=
## 6. The criterion

The criterion is equations 1 to 4 of {cite:t}`abherve2023`:

$$
\begin{aligned}
J_{signed} &= D_{so} - D_{os}, &
J &= \lvert J_{signed} \rvert, \\
D_{optim} &= \tfrac{1}{2}\,(D_{so} + D_{os}), &
r_{optim} &= D_{optim} / h_{obs} .
\end{aligned}
$$ (eq-criterion)

When the simulated network is empty, $D_{so}$ has no support, and the residual
is set to $J_{signed} = -L_{cap}$: the negative value a root search needs at the
end of its interval where nothing seeps.

**The cost is $J$, and its zero is a crossing.** The two curves $D_{so}$ and
$D_{os}$, drawn against the calibrated parameter, cross, and the crossing is the
answer. $D_{optim}$ is large at both ends of a sweep, so it has an interior
minimum, and minimizing it is a tempting substitute. It is a different estimator:
nothing places its minimum at the crossing.

```{eval-rst}
.. plot:: theory/figures/downslope_crossing.py
   :alt: Two curves against the calibrated ratio on a log axis. The distance from the simulated to the mapped network falls as the ratio grows, the distance from the mapped to the simulated network rises, and they cross where J is zero. The dotted mean of the two has its minimum further right.

   :math:`D_{so}` and :math:`D_{os}` against :math:`K/\bar N` on a toy
   catchment of 60 by 60 cells of 20 m. No solver runs: a cell is a source when
   the recharge it drains exceeds what a 30 m saturated thickness carries down
   its slope, :math:`\bar N A_d > K B s\,w`, and the map holds the cells
   draining more than 0.03 km². Every distance is a call of the code. The curves
   are steps, because the masks are discrete. The minimum of :math:`D_{optim}`
   (dotted) is not at the crossing.
```

The two estimators are needed and are not interchangeable. Inside one model
structure, $J$ finds the parameter, and $D_{optim}$ cannot separate two points
that both balance. Between structures already balanced at $J = 0$, only
$D_{optim}$ separates them. A network target names them apart in
{toml}`metric|calibration.targets.<name>.metric`: `distance_gap` is the cost $J$
and carries the signed residual, `distance_mean` is $D_{optim}$, a diagnostic.
A map of the reaches that flow all year is a second target, with
{toml}`observed|calibration.targets.<name>.observed` set to
`data.hydrography.permanent`.

(downslope-validity)=
## 7. When a result is valid

**The length scale.** $h_{obs}$ is the median distance between the centers of
cells that share an edge, over the mapped cells of $\Omega_o$: the cell size on a
regular grid, the size of the fine cells on a mesh refined along the streams. It
is static, since the map does not move with $K$.

**The bound.** The paper reads $r_{optim} \leq 2$: two cells, one of which
budgets for the error of the map. The code writes it as a length:

$$
D_{optim} \leq V, \qquad V = 2\,\max(h_{obs},\ \sigma_o) .
$$ (eq-validity)

With no declared accuracy, $V = 2 h_{obs}$, the bound of the paper. A declared
{toml}`position_accuracy|calibration.targets.<name>.position_accuracy` $\sigma_o$
above $h_{obs}$ widens $V$ and leaves $r_{optim}$ comparable with the paper. A
declared {toml}`valid_length|calibration.targets.<name>.valid_length` replaces the
computation. The bound qualifies the value without replacing it: each trial
publishes `r_optim` and `r_optim_valid`, and the session warns when the
streams of the answer lie further from the map than $V$.

**The map against the surface.** Wherever the mapped lines do not sit in the
talwegs of the model top, the distances measure a disagreement between two
datasets rather than hydrogeology. The code computes the share of the
downstream closure of the map that the map itself holds, inside the catchment:

$$
\alpha_o = \frac{\lvert \mathcal{O} \cap \Omega_o \rvert}{\lvert \mathrm{closure}(\mathcal{O}) \cap \Omega_o \rvert},
$$ (eq-alpha)

which the map is checked against. A value below 0.9 is a warning, and so is a clipped map whose closure ratio
moves with the support.

(downslope-identifies)=
## What the criterion identifies

Take a steady water-table aquifer with drains at the surface whose conductance
is derived from $K$, {eq}`eq-drain-conductance`. Per unit area, the balance of a
cell is

$$
\nabla \cdot \bigl( K\, B\, \nabla h \bigr) + N = \frac{K}{b_d}\,\bigl(h - z^d\bigr)_+ ,
$$ (eq-k-over-n)

with $B$ the saturated thickness ({eq}`eq-saturated-thickness`) and $z^d$ the
drain elevation, the cell top by default. Dividing by $K$ gives

$$
\nabla \cdot \bigl( B\, \nabla h \bigr) + \frac{N}{K} = \frac{1}{b_d}\,\bigl(h - z^d\bigr)_+ ,
$$

which depends on $N/K$ and on the geometry alone. When $K$ is scaled by one
factor everywhere and $N$ keeps its shape, the head field, and so the seepage
mask, the release flux and the criterion, depend only on $K/\bar N$. What the
criterion calibrates is that ratio, not $K$. A $K$ read from it inherits the
recharge series entirely: report $K/\bar N$ and name the recharge beside it.

The ratio reads with the recharge it was found under, the mean recharge
$\bar N$ each trial records, and with the saturated thickness $\bar B$, since a
thicker aquifer carries the same water at a smaller $K$.

(downslope-search)=
## How a search reaches the zero

The masks are discrete, so $J_{signed}$ steps over zero instead of reaching it.
On a real catchment $|J|$ never drops below three meters while the root is
bracketed to a factor 1.0015. The zero is a plateau whose width sets how
precisely the parameter is known. A bisection therefore stops on the width of its
bracket, taken on the logarithm for a parameter walked in log, never on the size of the residual. A
search that stops on $|J| < \epsilon$ may never stop at all.

Monotonicity is not proven, since the direction of variation was established on
three points. A sweep of evenly spaced points runs first, and it sees every
crossing instead of assuming there is one. The narrowest interval with a change
of sign is halved, and the report says so when there are several. A bracket with
no sign change is refused, never closed: returning the better end would be a
minimized mean distance in disguise, which is the drift this criterion exists to
correct. The search never looks outside the declared bounds, so it asks to widen
them. When the model fails at the middle of the interval, the quarter points are
tried. The options are on {doc}`../reference/calibration-methods`.

The budget is known before the first solve. It counts the sweep, the halvings
that bring one sweep interval to the tolerance, and two spare trials for a sweep
point that fails. When places are free in parallel, the middles the next
halvings may ask are played in advance.

The width reported beside the value is read on the signed gap of the trials
already played, so no solve is added. It holds the values where the gap stays
within the accuracy of the map, $V$, with a straight line between two trials.
This is a tolerance of the map and not a confidence interval.

## Assumptions

- Water leaves a cell by one receiver (single flow direction).
- The model top, flooded on the mesh graph, is the surface water follows.
- Distances are lengths along links between cell centers, not straight lines.
- The mapped network is independent of the DEM. It is never burned into the
  surface.
- The release flux is the whole of what leaves the aquifer for the surface.
- For the reading of $K/\bar N$: the state is steady, the drain conductance
  follows $K$, and $K$ is scaled by one factor while $N$ keeps its shape.
- The ratio $\tau_\mathrm{s}$, the mapped network and the ground are fixed over a
  search. The threshold follows the mean recharge $\bar N$ of each trial.

## Limits

What the code refuses:

- a target whose scored catchment differs from the delineated outline by more than
  its bound, before the first solve: an outlet on another branch, or a mesh too
  coarse for the catchment;
- a mapped network with no cell in the catchment. The message names the CRS as the
  first suspect;
- a heads rule that draws no stream: no free end on an active cell, every free
  end draining more than the other end of its reach, or every head lost;
- a maximal or minimal state on a run whose release holds no complete calendar
  year;
- a bisection on more than one parameter;
- a search of $K$ beside an exit whose conductance does not follow $K$, a drain with a
  written conductance, a routed stream or a lake, because {eq}`eq-k-over-n` does not hold
  there. When another parameter moves, the session warns.

What the code does not represent:

- **Monotonicity.** The criterion does not prove that $J_{signed}$ varies one way
  with the parameter. It checks it on a sweep.
- **$r_{optim}$ is not a quality indicator.** It measures agreement with the map,
  and it moves with the grid: refining a mesh lowers $h_{obs}$ and raises
  $r_{optim}$ at constant agreement. Two verdicts are comparable when their
  validity lengths are.
- **Tail statistics.** Reading $r_{optim} \leq 2$ as "the typical gap is under
  two cells" is wrong when the median distance is zero.
- **The surface is not repaired.** {toml}`site.conditioning` conditions the DEM
  before the catchment is delineated (`fill`, the tool of the paper, or `breach`
  {cite:p}`lindsay2016breaching`, or `capped_breach`). A DEM its source declares
  conditioned is routed as it is. The criterion always floods the model top on the
  mesh, so a breached raster reaches it only through the domain and the outlet.
- **The recharge of the steady state.** $K$ is only readable with the $\bar N$ and
  the window it was averaged over printed beside it. The paper reads a normal of
  sixty years, 1960 to 2019, so a short window is a departure to declare. A window
  across 31 July 2015 reads a break of the SIM2 product: the summer drainage over
  the Nançon no longer falls under 0.3 mm/day after it ({doc}`soil-reservoir`).
- **The visible flow.** In one state the simulated network is the closure of the
  sources, whatever it carries. A visible flow exists in a transient run only, on a
  maximal or minimal state, with
  {toml}`visible_flow|calibration.targets.<name>.visible_flow`
  ({doc}`../results/stream-network`), so such a score and a one-state score do
  not read the same network.
- **Intermittent reaches.** A complete map mixes the reaches that flow all year with
  those that flow part of it. A one-state target scores it against one state, so an
  intermittent reach counts as if it flowed in that state. Only a map that says
  which reach is permanent separates the two, and the code does not know when an
  intermittent reach flows.
- **The resolution of the DEM.** The model top and the descent come from the DEM,
  so the simulated network cannot sit closer to a talweg than the DEM places it. A mesh
  finer than the DEM does not place it better. Under the heads rule the map is drawn on
  the same descent and shares that error. Under `crossing` or `touch` it is drawn where
  the lines are, so a talweg the DEM shifts leaves a distance that no parameter closes.
- **Tracing error and snapping.** The cost reads the mapped lines as exact. The
  declared accuracy enters the validity length only. Under the heads rule a head
  lands up to the radius from its point, on a cell that drains at least the minimal
  area. A head that lands in the next talweg, or is lost, changes the drawn map,
  and no part of that uncertainty is carried into the score.
- **Domain of validity.** The method was built for unconfined aquifers in a
  temperate humid climate, with gentle gradients and a strong groundwater-stream
  connection. Outside that, the criterion still computes, and it means less.

## Measured

**A twin with six heads.** A comb basin of 5600 cells of 20 m makes a network one
cell wide at $K/\bar N = 600$, and that network, written as a map of six lines, is
the truth. The search finds $K$ again to 0.45 per cent on MODFLOW-NWT, MODFLOW 6
and a Voronoi mesh, with $J = 0$, inside a band of 3 per cent that the width of the
zero plateau and the stop of the search set. A map drawn at another $K$ gives that
$K$. A wrong map moves the answer, and the last two rows below are what a balanced
$J$ does not show:

| The map | $K$ off by | $D_{optim}$ | $r_{optim}$ valid |
|---|---|---|---|
| The truth | 0.45 % | 0 m | yes |
| One head missing | 6.5 % | 2.2 m | yes |
| All valley heads three cells low | 8.6 % | 0.3 m | yes |
| All valley heads five cells south, three valleys shorter and two longer | 2.4 % | 6.0 m | yes |
| 200 m off, five of six heads lost | a factor of 9.6 | 0 m | yes |

The bound of two cells passes every row, so it does not check a map. Read
$D_{optim}$ against zero on a twin, and on any run compare the drawn map with the
data: the reach under a lost head leaves the map and $K$ reads higher. A map that
wanders a cell off its talwegs below its heads gives the same $K$ to the last bit
under the heads rule, and $K$ 11.6 per cent low under the crossing rule.

**On the Nançon.** The default grid of 27 004 cells, recharge over
2000 to 2002, with the 29 heads the cut map holds, none lost (31 under D4), is below.
One root over four decades of $K$ in each case.

| Case | $K$ (m/s) | `Sy` | NSE | $J$ (m) | $D_{optim}$ (m) | Mapped cells | $K$ where $\lvert J \rvert$ is under one cell |
|---|---|---|---|---|---|---|---|
| Heads, D8 | 1.01e-4 | 0.0253 | 0.9580 | -1.46 | 105.0 | 471 | 7.82e-5 to 1.09e-4 |
| Crossing, D8 | 1.06e-4 | 0.0253 | 0.9576 | 2.63 | 112.2 | 496 | 7.65e-5 to 1.26e-4 |
| Heads, D4 | 8.82e-5 | 0.0253 | 0.9588 | 2.89 | 98.0 | 659 | 8.11e-5 to 1.13e-4 |

The two rules agree on $K$. The 5.5 per cent between them is about the size of the tie
under heads, where trials from 1.01e-4 to 1.06e-4 m/s read the same $J$. Heads misses 99
cells and adds 167 where crossing misses 195 and adds 232, and its root is no sharper:
$\lvert J \rvert$ stays under a tenth of a cell over about 6 per cent of $K$ under both rules.

D4 moves $K$ by 12.4 per cent, far more than the tie. Its root sits just above a step of the
curve, where $J$ falls by 62 m over 0.2 per cent of $K$, and $D_{optim}$ is not
comparable, because the walk differs. It draws 40 per cent more cells, and its catchment
leaves the outline by 1.1 per cent against 0.2. On a twin whose valleys run along the
grid diagonal it leaves the outline by 17 per cent, which the bound refuses, and with
the bound lifted it lands 4.5 per cent off against 2.4 per cent for D8. On valleys
along the grid axes the two are equal.

The hydrograph does not decide. NSE moves by 1.2e-3 over these three values of $K$,
and `Sy` stays within the 5 per cent the search stops on.

**K and Sy on two maps.** A twin whose two maps, permanent and complete, come from a
run at a known $K$ and `Sy` finds $K$ to a few per cent. It does not find `Sy`: over
a factor of 16 in `Sy`, $\lvert J \rvert$ stays under one cell on both maps at the
true $K$. So the maps are a target for $K$, and `Sy` comes from the hydrograph.

**The step of D4.** The 12.4 per cent of D4 comes from one cell. It lies on a hillslope at 170 m, and it dries between $K$ = 8.697e-5 and 8.715e-5 m/s. With it go 37 cells of stream under D4 and 27 under D8, all absent from the map. Under D4 this takes $J_{signed}$ from +65 to +3.0 m, within 3 m of zero, and the root falls just above it. D8 loses the same cell at the same $K$, and $J_{signed}$ stays positive, from 83 to 34 m. A solver closure a hundred times tighter gives the same $J$, so the step belongs to the model and not to the solver. Under D4, $K$ is set by that one cell, and its narrow band is apparent precision.

**Comparing structures.** Two structures compare only at an equal balance, so a plain bisection closes the root of $J$ at each one and gives its $D_{optim}$. On the Nançon, thicknesses of 10 to 90 m give $D_{optim}$ of 142, 168, 107, 112 and 123 m, each at its own root, except 10 m, whose root lies above the upper bound of $K$
used here, so that bound has to be widened. Between 17.3 and 90 m, $K \cdot \bar B$ stays within 13 per cent, as the ratio $T/\bar N$ predicts. One step of $J$ moves $D_{optim}$ by 30 m at 17.3 m, so a smaller gap between two structures says nothing. Scoring $D_{optim}$ without the balance finds 105 m at $J$ = +24 m, with a network 21 per cent longer than the map.

**Triangles.** The twin has no triangle column. With XT3D and Newton, MODFLOW 6 keeps cycling by 2 to 5 cm on one border triangle, whatever the under-relaxation. Without Newton it closes, and the side triangles then seep beside the talweg. The network is wider than one cell, so no map of lines can equal it. The Voronoi column, whose cells follow the talwegs, passes.

## See also

- {doc}`calibration/inverse-problem-formulation`: the targets, the metrics and
  the search.
- {doc}`exits/simulated-network`: the sources and the closure.
- {doc}`../results/stream-network`: how the model makes streams, in plain
  words.
- {doc}`bibliography`: the full list of references.
