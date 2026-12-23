# Drains and evapotranspiration at the top of the model

Two exits act at the top of the model. A drain discharges where the water table
reaches the ground. The evapotranspiration package draws water where the water
table is shallow. Recharge is not an exit, but it decides what the
drains carry, so it opens this page.

::::{dropdown} Notation of this page
```{hmp-notation}
head ztop k recharge cell cell-area drain-conductance drain-floor drain-bed drain-band
drain-elevation et-rate et-surface extinction et-offset
```
::::

(drains-recharge)=
## Recharge in

MODFLOW 6 reads the recharge as one array per stress period (RCHA), put on the top layer or on
the first active layer below it
([RCHA input guide](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-rcha.html)).
HydroModPy adds one rule: the recharge is set to zero on lake cells. The lake already takes its
own rain through LAK, and otherwise RCHA would move the recharge of a lake cell to the first
active cell under the lake, so the rain would be counted twice.

The recharge comes from a value or a record ({toml}`model.recharge`) or from the daily soil
reservoir of {doc}`../soil-reservoir`. How it becomes one value per stress period, and how a
negative recharge is split, is on {doc}`../forcing`.

(drains-et)=
## Evapotranspiration out

Both MODFLOW solvers use the same linear law {cite:p}`harbaugh2005,langevin2017`: the package
draws water at the full rate $E^\mathrm{et}_n$ when the head is at or above the surface
$z_\mathrm{et}$, and at a rate that falls linearly to zero at the depth $d_\mathrm{ext}$ below
it (input guides: [EVTA](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-evta.html),
[EVT](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-evt.html)). HydroModPy chooses the
rate, the surface and the depth from what the package takes, the same for both solvers.

| What is taken | Rate $E^\mathrm{et}_n$ | Surface $z_\mathrm{et}$ | Depth $d_\mathrm{ext}$ |
|---|---|---|---|
| A negative recharge alone | the deficit $N^-_k$ | $z_{\mathrm{top},n} - o_\mathrm{et}$ | 1 m |
| A potential rate | that rate, plus the deficit | $z_{\mathrm{top},n} - o_\mathrm{et}$ | 2 m |
| The demand a soil left | the demand the soil left unmet | $z^d_n - o_\mathrm{et}$ | 2 m |

$z^d_n$ is the drain elevation of the cell (below): the top of the column, lowered by half the
band when there is one. The surface of the soil residual sits there because the soil has already
taken the demand it could, and what is left may only draw from water that would otherwise reach
the drain.

The depth is {toml}`model.evapotranspiration.extinction_depth` and the offset $o_\mathrm{et}$ is
{toml}`model.evapotranspiration.surface_offset`. A written value wins, and the depths of the table
are the ones used without it. Unset, the offset is 0 m for a negative recharge alone and with a
soil, where the reference is the drain elevation. It is 2 m under a written or loaded rate, where
the reference is the topographic surface. This 2 m comes from no
source: it reproduces the first versions of HydroModPy. The potential rate is
{toml}`model.evapotranspiration.rate`, or else `[data.pet]`.

Lake cells carry no aquifer evapotranspiration, because a lake evaporates through LAK. The sea
and the cells of a `stream` boundary carry none either. The Boussinesq solver refuses a
`[model.evapotranspiration]` table.

(drains-law)=
## The drain law

The drain is the one-sided law of the DRN package of both MODFLOW solvers
{cite:p}`harbaugh2005,langevin2017`: it removes water in proportion to the head above the drain
elevation $z^d_n$ and never feeds the aquifer (input guide:
[DRN](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-drn.html)). In HydroModPy the drain
stands for seepage at the ground surface, and {toml}`model.drain` turns it on. There is one row
per cell, in the top active layer, at the elevation of the top. The cells outside the model, the
sea cells, the cells of a named fixed head, the cells that host a stream reach and the lake
cells carry no row. The cells on a side keep theirs. {toml}`model.drain.cells` keeps the rows of
one side or cell group only. A drain does not read $D$: its elevation is $z_{\mathrm{top},n}$,
never the filled $\tilde z_n$. A steady run with a recharge and no drain, boundary, stream or
lake is refused, because the water has nowhere to leave.

(drains-conductance)=
## The conductance

A declared {toml}`model.drain.conductance` is a conductance per cell, with the floor:
$C_n = \max(C^\mathrm{decl}, C_\mathrm{min})$. When none is declared, which is the case of
example 04, each drain derives its conductance from the conductivity of its cell:

$$
C_n = \max\!\left(\frac{K_n\,a_n}{b_d},\ C_\mathrm{min}\right).
$$ (eq-drain-conductance)

The thickness $b_d$ is that of the clogging layer at the bottom of a
watercourse, decimeters to a meter. It is not the thickness of an aquifer layer.
A cell passes its own recharge when the head stands above the drain elevation by

$$
h_n - z^d_n = \frac{N_n\, a_n}{C_n} = \frac{N_n\, b_d}{K_n} .
$$ (eq-drain-excess)

The excess does not depend on the size of the cell. It depends on $K/N$, the
ratio a network calibration searches ({doc}`../downslope-distance`), and on
$b_d$. The drain is meant to be a seepage face: $K$ and the recharge decide where
the water surfaces, and the drain must not limit it. The floor $C_\mathrm{min}$
exists only for a degenerate cell, a zero conductivity for instance, whose
formula would give a conductance MODFLOW reads as no drain at all.

A declared zero selects the derivation, it does not close the boundary, and a negative value is
refused. The conductance is static unless the value is a series. A period is written only when
the declared value changes, and MODFLOW reuses the last data for the periods left out.

The bed thickness $b_d$ is {toml}`model.drain.bed_thickness` and the floor
{toml}`model.drain.floor`. The Boussinesq solver derives its drain conductance with the same
$b_d$ ({doc}`../boussinesq`).

A search of K on a stream network is refused when a written floor holds a conductance at the low
bound of K, because that drain does not follow K.

(drains-band)=
## The discharge band

A single drain elevation says that the land inside a cell is flat. The USGS
remedy is a sub-cell discharge band, not an edit of the elevation
{cite:p}`langevin2017`, with a depth that can come from the standard deviation of
the fine land surface elevations inside the cell {cite:p}`feinstein2020drain`.
With a band of depth $\delta$
({toml}`model.drain.band_depth`), the drain sits lower and its conductance
grows:

$$
z^d_n = z_{\mathrm{top},n} - \frac{\delta}{2},
\qquad
C^{\delta}_n = C_n\,\frac{b_d}{\delta}.
$$ (eq-drain-band)

The factor is the bed thickness and not the cell area: the conductance it scales
is already $K_n a_n / b_d$, so the product is $K_n a_n / \delta$, the conductance
of a band of depth $\delta$. With the derived conductance, $b_d$ drops out. The
cell begins to discharge before the head reaches its mean elevation, and discharges harder as
the head climbs into the band. No elevation is raised and no DEM is rewritten. MODFLOW 6 solves
its own band with a smooth curve. This rule is the piecewise equivalent, applied alike by both
MODFLOW solvers.

The seepage mask of {doc}`simulated-network` reads the band: a banded cell discharges at
$z_{\mathrm{top},n} - \delta/2$ and never climbs back to its top.

(drains-sink-fill)=
## The other answer: no drain in the pits

{toml}`model.drain.skip_depressions` sets the conductance to zero in every cell that sits in a
closed depression of the top. The depressions are found on the solver mesh by a priority flood
seeded on every cell water can leave the domain through, counted on the shared faces that
MODFLOW connects. Both MODFLOW solvers read the same rows. No manual or USGS document removes a
discharge boundary where a pit is found, so this is off by default. The band and this key
answer the same question in opposite directions.

(drains-worked-cell)=
## One cell, by hand

A cell of 25 m by 25 m ($a_n = 625$ m²), $K = 10^{-7}$ m/s, and a recharge of
439 mm per year, $1.39 \times 10^{-8}$ m/s. The conductance and the head the
drain needs to pass the recharge, from {eq}`eq-drain-conductance`,
{eq}`eq-drain-excess` and {eq}`eq-drain-band`:

| Drain bed $b_d$ | Band $\delta$ | $C_n$ (m²/s) | Drain elevation | Head above it |
|---|---|---|---|---|
| 30 m | none | $2.08 \times 10^{-6}$ | $z_\mathrm{top}$ | 4.17 m |
| 1 m | none | $6.25 \times 10^{-5}$ | $z_\mathrm{top}$ | 13.9 cm |
| 0.1 m | none | $6.25 \times 10^{-4}$ | $z_\mathrm{top}$ | 1.4 cm |
| 1 m | 0.5 m | $1.25 \times 10^{-4}$ | $z_\mathrm{top} - 0.25$ m | 7.0 cm |

The first row takes a layer thickness as the bed. The drain, not the aquifer,
then limits the discharge. In the last row the head stands 7.0 cm above a drain
25 cm under the top: the cell passes its recharge 18 cm under the ground.

```{eval-rst}
.. plot:: theory/figures/exits_drain_curves.py
   :alt: Drain discharge divided by the recharge of the cell, against the head minus the model top, for the four rows of the table. The 30 m bed stays near zero, the 0.1 m bed rises steeply at the top, the banded drain starts 25 cm below the top.

   The four rows of the table as curves, from the drain rows the model builds. The dashed line is the discharge that passes
   the recharge of the cell. The 30 m bed reaches it 4.17 m above the top, off
   the figure.
```

## Assumptions

- A drain is a seepage face: the head the drain itself needs to pass the
  recharge is small beside the thickness of the aquifer.
- The land inside a cell is flat, unless a band is declared.
- Recharge is a flux set from outside. It does not read the water table.

## Limits

- **A drain cell has one elevation.** The band is the one remedy. It applies to every drain cell
  alike and classifies nothing.
