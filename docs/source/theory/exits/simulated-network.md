---
run: example-04-run
---

# Where the water table reaches the surface

The model produces sources, not a stream network. A cell where the aquifer
releases water to the surface is a point where water appears, not a reach. The
simulated network is built from those points, in four levels that should not be
confused:

1. the cells where the water table reaches the drain: the seepage mask;
2. how much water the aquifer releases in each cell: the release flux;
3. where the water goes on the descent $D$: the accumulated flux;
4. the cells a stream criterion counts as flowing: the simulated network.

The last section lists the line networks a run holds. The criterion a calibration minimizes
against a mapped network is on {doc}`../downslope-distance`.

::::{dropdown} Notation of this page
```{hmp-notation}
head ztop recharge recharge-mean package-flow cell cell-area drain-band seepage-mask
drain-outflow release-flux accumulated-flux seep-ratio routed-discharge visible-flow sources
simulated-network descent
```
::::

```{eval-rst}
.. plot:: theory/figures/exits_toy_network.py
   :alt: Four maps of a toy valley of 24 by 24 cells. The seepage mask covers the valley floor; the release is largest downstream; the accumulated flux grows along the valley; the last map shows the sources and the cells added by the downstream closure.

   The four levels on a toy valley. The water table is a subdued copy of the
   top, not a solve; every step after it is a call of the code:
   ``seepage_mask``, the outflow of a drain, ``accumulate_on_downhill_graph`` on
   :math:`D`, and ``build_simulated_network`` with :math:`\tau_\mathrm{s} = 0.5`.
   In the last map, the light cells join the sources downstream: they carry water
   and release none.
```

(network-seepage)=
## 1. The seepage mask

The water table of a cell is the head of its uppermost layer with a finite
head. A cell seeps in period $t$ when the water table reaches the drain:

$$
m_n(t) = \begin{cases} 1 & h^{\mathrm{wt}}_n(t) \geq z_{\mathrm{top},n} - \delta/2,\\ 0 & \text{otherwise.}\end{cases}
$$ (eq-seepage-mask)

With no band, $\delta = 0$ and the test is against the top
({doc}`drains-and-et`). The Boussinesq solver reports a surface excess of its
own and uses it instead: the cell seeps where the flux is
positive. The mask says that the water table reached the ground, not how much water left.

(network-release)=
## 2. The release flux

The budget gives the flow $\Phi_{n,p}$ of each package into each cell, negative
when the aquifer loses water. The drain outflow $q^\mathrm{drn}_n$ is the drain flow
added to the part handed to the mover, then clipped to its positive part in each
layer and summed over the layers.
A run whose streams are an SFR network sends most of its water through that
package, so the drain alone misses it. The release flux is the union of every
path from the aquifer to the surface:

$$
q^\mathrm{rel}_n(t) = q^\mathrm{drn}_n(t) + \max(-\Phi_{n,\mathrm{sfr}}, 0) + \max(-\Phi_{n,\mathrm{lak}}, 0)
+ \max(-\Phi^{\mathrm{stream}}_{n,\mathrm{chd}}, 0) + \max(q^{\mathrm{ex}}_n, 0).
$$ (eq-release-flux)

$\Phi^{\mathrm{stream}}_{n,\mathrm{chd}}$ is the fixed-head flux of the cells
that carry the river role ({doc}`head-boundaries`), stored as
`constant_head_stream`. The last term is the surface excess of the Boussinesq
solver, the only path out of that solver, already an outflow. The plain
fixed-head term stays out: a sea or a side boundary is water leaving sideways,
not a release to the surface.

The stream-network criterion reads the same union off the budget, so the network a
calibration scores and the network the maps draw come from one quantity. It is the field
`groundwater_release`, rebuilt on read from the budget fields of the run
({toml}`run.fields`).

(network-accumulation)=
## 3. The accumulated flux, on D

The drain outflow is routed downstream on the stored descent $D$
({doc}`routing-on-the-mesh`): the accumulated flux $F_n$ of a cell is its own
outflow plus that of every cell upstream, the usual flow accumulation on a
single-flow-direction graph {cite:p}`ocallaghan1984`. High values mark the
confluences and the persistent branches. $F_n$ is a routed diagnostic: the same
water is counted again in every cell downstream, so the sum of $F$ over the cells
is not a water budget. Use the budget for a mass balance. $F$ is the field
`drain_outflow_accumulated`, and the same routing applied to the release flux gives
`groundwater_release_accumulated`. Both are rebuilt on read.

(network-flowing)=
## 4. The simulated network

The network that a calibration scores, and that the stream maps draw, is not a
threshold of $F$. It is built from the release flux on the graph of the stream
criterion ({ref}`routing-criterion-graph`), in two steps.

**The sources.** A cell is a source in period $t$ when its release exceeds a
share of the mean basin recharge over its own area, strictly:

$$
\Sigma(t) = \{\, n : q^\mathrm{rel}_n(t) > \tau_\mathrm{s}\,\bar N\,a_n \,\} .
$$ (eq-sources)

$\bar N$ is the mean recharge rate of the run. Each period counts by its length,
as in a steady rate at `"mean"`, and takes the mean of its finite rates over the cells,
weighted by their area, so that the small cells of a refined mesh do not outweigh
the large ones. The threshold is a flux per unit of area, not a discharge, so
that the network follows the physics and not the refinement of the mesh: a fixed
discharge would be nine times harsher on a cell three times smaller. The share is
{toml}`calibration.targets.<name>.seepage_threshold`, $10^{-4}$ by default, and a value of
zero is the purely geometric criterion. The test is made on the flux, not on the
head, which moves a lot when the drain conductance moves. $\bar N$ is read back from
the built model at every trial of a calibration, and a change between two builds is
logged as a warning: the threshold is meant to be frozen over a search.

**The closure.** The simulated network $\mathcal{S}$ is the downstream closure
of the sources: every cell the water of $\Sigma$ flows through, $\Sigma$
included. When a visible flow $\Phi_\mathrm{vis}$ is set, a cell of the closure
must also carry it, as the release of the sources routed down the same graph:

$$
\Phi_n(t) = \sum_{m\,:\,m \rightsquigarrow n} q^\mathrm{rel}_m(t)\,\mathbb{1}[\,m \in \Sigma(t)\,] \;\geq\; \Phi_\mathrm{vis} ,
\qquad \Phi_n(t) > 0 .
$$ (eq-visible-flow)

The sum runs over the sources whose chain passes through $n$. The visible flow
({toml}`calibration.targets.<name>.visible_flow`, 1 L/s by default) is a discharge with its
unit, or a share of the discharge at the outlet in the same period; zero is the geometric
definition. The routed discharge never falls
downstream, so the network stays closed downstream whatever the threshold. It is
a routed seepage discharge, not a river discharge: no runoff and no bed loss
enter it. It exists in a transient run only, in the two-bound mode and in the
persistence figures: a search in one steady state scores the closure alone.

Over a transient run, the criterion counts, for each complete calendar year, the
periods each cell flows, and builds a maximal and a minimal extent from those
counts. The two rules are durations ({toml}`calibration.targets.<name>.flowing_at_least` and
{toml}`calibration.targets.<name>.dry_at_most`), rounded to whole periods of the run. A monthly
period counts 30.4375 days and a yearly one 365.25 days, so "1 month" is one monthly period.
The days compared need at least one complete calendar year, else the run is refused
(`HMPY.E1002`); {toml}`calibration.targets.<name>.state` = `"last"` reads the last period of
these days instead. How a network is scored against a mapped one is on
{doc}`../downslope-distance`.

(network-diagnostics)=
## The line networks of a run

| Role | The network |
|---|---|
| `reference` | the mapped network read from {toml}`data.hydrography` |
| `reference_permanent` | the reaches of the mapped network that flow all year, when the source says which |
| `generated` | the network traced on the routing of the DEM, {toml}`site.streams` |

A mapped network is never a model input: it enters a criterion or a figure, never the model top
or the routing.

Two of these networks are compared as lines, each widened by a tolerance of 50 m by default. The
run holds the second one when its project writes {toml}`site.streams`, here with
`streams = { threshold = "0.5 km2" }`:

```python
from hydromodpy.terrain.network_overlap import network_overlap

mapped = run.table("stream_network_observed")
found = network_overlap(mapped, run.table("stream_network"), tolerance=50.0)
print(found.reference_coverage, found.candidate_match, found.f1, found.hausdorff)
```

`reference_coverage` is the share of the mapped length inside the widened DEM network,
`candidate_match` the share of the DEM network inside the widened mapped one, `f1` their harmonic
mean and `hausdorff` the largest distance between the two, in metres. `matched`, `missing` and
`extra` are the lines themselves, to map them. This comparison ignores the divides, the downslope
distance of {doc}`../downslope-distance` does not.

## Assumptions

- The release flux is the whole of what leaves the aquifer for the surface.
- The threshold $\tau_\mathrm{s}$ and the mean recharge $\bar N$ are frozen over
  a search.

## Limits

- **The accumulated flux is not a budget.** It counts the same water in every cell downstream.
- **The simulated network is a mask computed on read.** It is not a stored line network.
- **The size of the threshold.** $\tau_\mathrm{s}$ is a share of a cell's own recharge. A cell
  that collects drainage from upslope releases more than the recharge that falls on it, so a
  small share excludes few cells. No value is given here as the one to use.
