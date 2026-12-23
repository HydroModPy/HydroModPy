# Rain and evaporation: the forcing

The aquifer model does not see days: it sees stress periods, and one rate per cell for each
period. This page gives the rules that turn daily series and daily grids into those rates.
How observations are put on the same periods is on {doc}`time-alignment`. The keys are in
{toml}`[model.recharge]|model.recharge`,
{toml}`[model.evapotranspiration]|model.evapotranspiration` and {toml}`[run]|run`, and the
code is in `hydromodpy/model/`. The daily soil reservoir ({doc}`soil-reservoir`) is here one
more source of daily grids.

::::{dropdown} Notation of this page
$k$ is a stress period, $n_\mathrm{per}$ the number of periods. $j$ is one sample
of a record, stamped $t_j$. Rates are volumes per area and per time, so lengths
per time. A positive recharge adds water to the aquifer; a positive ETP removes
it. Every symbol of the site is on {doc}`notation`.

```{hmp-notation}
period area-catchment recharge run-window period-edge n-periods sample record-step
period-value period-rates steady-rate recharge-parts runoff-volume extinction
```
::::

(forcing-window)=
## 1. The window is cut into periods

The edges start at $b_0 = t_0$ and advance by one step $\Delta t$ until the first
edge that reaches the end of the last day:

$$
b_{k+1} = b_k + \Delta t,
\qquad
b_{n_\mathrm{per}} = t_\mathrm{end} + 1\ \text{day}\quad(+ 1\ \text{hour for an hourly step}).
$$ (eq-period-edges)

Period $k$ is the half-open interval $[b_k, b_{k+1})$. The end date is part of the
run, so the last edge is the day after it. A step that does not land on that edge
is refused: the window is not aligned with the step.

The window comes from {toml}`run.start`, {toml}`run.end` and {toml}`run.step`. A run
without dates is one steady period. A steady run ({toml}`run.regime`) is one period over the
whole window, whatever the step. {toml}`run.substeps` cuts each period into solver steps, and
the rate of a period holds for all of them.

```toml
[run]
start = 2000-01-01
end = 2009-12-31
step = "1 month"
```

(forcing-series)=
## 2. One series per variable

A rate comes from one of two places. It is written in `[model]` as a number with its unit, a
list with one value per period, a CSV file, twelve monthly values, four seasonal values or a
chain of pieces ({toml}`model.recharge`). Or it is loaded by `[data]` as station records or
grids. Writing both for the same variable is refused. Records and grids are then reduced to
the shape the flow needs by {toml}`model.recharge.spread`:

| `spread` | Stations | Grids |
|---|---|---|
| `"auto"` | averaged into one series | kept as a grid |
| `"uniform"` | averaged into one series | the catchment mean on every cell |
| `"distributed"` | placed on the cells | kept as a grid |

Several stations are averaged at each stamp with equal weights. A grid is placed on the cells
of the mesh by the method of {toml}`model.recharge.interpolation` (`nearest`, `linear`,
`idw` or `area`). With `area`, each pixel is weighted by the area it shares with the cell
polygon, so the rate of a cell times its area is the integral of the grid over the cell, and
the volume over the domain is the integral of the grid. A cell that no finite pixel reaches
takes the nearest pixel. Stations have no footprint, so `area` refuses them. The
evapotranspiration has the same two keys. A mesh of one cell always reads the area mean of a
grid over the catchment, at each step of the grid, and takes no point method.

(forcing-units)=
## 3. Units

Every rate is in m/s inside the code. A number written in `[model]` carries its unit, in the
text (`"0.8 mm/day"`) or in {toml}`model.recharge.unit`, and a bare number with no unit is
refused. A loaded record is converted from the unit it declares, and a loaded grid is in
mm/day. A sample is a rate. The code averages samples and never sums them: a monthly total in
mm must be turned into mm/day before it is given to the model.

(forcing-coverage)=
## 4. A record gets one value per period

One rule holds for every forcing record: a CSV series, a station, or a grid with a time axis,
which is averaged pixel by pixel before it is placed on the mesh.

**Samples inside the period.** Period $k$ takes the weighted mean of the samples
stamped inside it:

$$
\bar x_k = \frac{\sum_{t_j \in [b_k,\, b_{k+1})} w_j\, x_j}{\sum_{t_j \in [b_k,\, b_{k+1})} w_j}
\qquad \text{if a sample lies inside.}
$$ (eq-period-value)

A record with one sample per calendar month or year gives each sample the length
of its month or year as $w_j$, whether the sample is stamped at the start of the
month, at its end or on the same day of each. Any other record has $w_j = 1$. So
the mean is the time mean for a record with one sample per equal step, per month or
per year, and only for those. Several gridded records that cover one period are
averaged with equal weights.

**No sample inside.** Each sample stands for one step $\Delta t_r$ of the record, the
median spacing of its stamps, and a record of one sample stands for all later
time. A record with one sample per calendar month or year gives the interval of that month or
year instead. A period with no sample inside is covered when the latest earlier sample covers
it without a hole longer than one step of the record, and takes that sample. So daily data on
hourly periods, or a single missing day, are covered.

**Not covered.** A period before the first stamp, past the end of the last sample (including a
record that stops inside the period), or crossed by a hole longer than one step of the record,
is not covered. {toml}`run.outside_record` decides: `"refuse"`, the
default, stops the run; `"warn"` warns; `"ignore"` says nothing. Under the last two, the
period takes the latest earlier sample, and the first sample before the record.

```{eval-rst}
.. plot:: theory/figures/forcing_period.py
   :alt: Six monthly periods and a weekly record with a gap over March that ends in late April.
      January, February and April take the mean of their samples; March and May take the
      sample in force; June is not covered.
   :caption: A weekly record on six monthly periods. Each sample stands for the interval up
      to the next one, and the last for one step. March holds no sample and takes the one in
      force, May is still inside the last step, June is past it and stops the run by default.
```

Four records on monthly periods from 1 January 2000:

| The record | Window | Under `"refuse"` | The periods take |
|---|---|---|---|
| daily, 1 mm/day in January, 3 in February, 5 in March | January to March | runs | 1, 3, 5 |
| 2 on 1 January and 6 on 1 March | January to March | runs | 2, 2 (in force), 6 |
| one sample, 4 on 1 February | January to March | stops: January is before the first stamp | 4, 4, 4 under `"warn"` |
| 60 daily samples from 1 January, valued 0 to 59 | January to June | stops: March to June are after the last step | 15, 45, then 59 four times under `"warn"` |

**The `last` rule.** A series written in the file, for the recharge, a well, a boundary or a
lake, has a key {toml}`model.recharge.on_period`. `"mean"` is the rule above. `"last"` reads
the record as a state that holds until it changes: period $k$ takes the latest sample at or
before $b_k$, and no coverage check applies. A loaded record always takes the mean.

(forcing-steady)=
## 5. Steady periods

A steady period stands for the long-term state a run starts from. It does not take the rate of
its own dates. {toml}`model.recharge.steady_rate` sets the rate $\hat N$ of every steady
period, and of no other period:

$$
\hat N =
\begin{cases}
\dfrac{\sum_{k} \Delta t_k\, N_k}{\sum_{k} \Delta t_k} & \texttt{"mean"},\\[1.5ex]
N_0 & \texttt{"first"},\\[0.5ex]
F & \text{a number } F,\ \text{written with its unit.}
\end{cases}
$$ (eq-steady-rate)

where $\Delta t_k$ is the length of period $k$. So the steady period receives the mean volume
of the record, and a short month weighs less than a long one. The steady periods are every
period of a steady run, and period 0 of a transient run when {toml}`run.first_period` is
`"steady"`, the default. A transient period keeps its own rate. The evapotranspiration follows
the same rule with {toml}`model.evapotranspiration.steady_rate`.

Four periods of equal length with rates 2, 4, 9 and 1. With lengths of 31, 28, 31 and 30 days, `"mean"` gives 4.025:

| Period 0 | `"mean"` | `"first"` | the rate 7 |
|---|---|---|---|
| first period steady | 4 | 2 | 7 |
| first period transient | 2 | 2 | 2 |

Periods 1 to 3 keep 4, 9 and 1 in both rows.

A run whose head starts from a steady solve ({toml}`model.initial.steady`) takes the mean
forcing of the run for that solve.

(forcing-negative)=
## 6. A negative recharge goes to the evapotranspiration

A net recharge can be negative: a series of rain minus evapotranspiration, for example. With
{toml}`model.recharge.negative` at `"evapotranspiration"`, the default, it is split into a
recharge part and a deficit part:

$$
N^+_k = \max(N_k,\, 0), \qquad N^-_k = \max(-N_k,\, 0).
$$ (eq-recharge-split)

The recharge package receives $N^+_k$ and the evapotranspiration package $N^-_k$. A transient
period keeps its own split. A steady period takes the steady rate on each part: `"mean"` gives
the time mean of $N^+_k$ and of $N^-_k$, `"first"` gives $N^+_0$ and $N^-_0$, and a rate $F$
gives $\max(F, 0)$ and $\max(-F, 0)$. So the net rate of a steady period is always the one the
key states. With `"refuse"`, a negative rate stops the run.

Boussinesq and the linear reservoir have no evapotranspiration, so they refuse a model with a
deficit.

The deficit is drawn from the water table of each cell, from the top of the column down to an
extinction depth of 1 m, or added to the potential rate when there is one. The two depths are
keys of `[model.evapotranspiration]`. Nothing is taken under the sea, a `stream` head or
a lake ({doc}`exits/drains-and-et`).

(forcing-solver)=
## 7. What the solver does with N and E

The recharge package adds $N_k$ times the cell area to each cell, and the evapotranspiration
package removes at most $E_k$, less as the head falls to the extinction depth. Both are
constant during a stress period. The packages are documented by MODFLOW:
[RCHA](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-rcha.html) and
[EVTA](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-evta.html) in MODFLOW 6
({cite:p}`langevin2017`), RCH and EVT in MODFLOW-NWT
({cite:p}`harbaugh2005,niswonger2011`). What HydroModPy decides is which rate reaches the
evapotranspiration package:

- With a potential rate, the one of the key
  {toml}`model.evapotranspiration.rate`, or else of `[data.pet]`, plus the deficit of
  {ref}`forcing-negative`. The surface is {toml}`model.evapotranspiration.surface_offset`
  under the ground and the depth is {toml}`model.evapotranspiration.extinction_depth`.
- With a soil reservoir, the demand the soil could not meet, taken from the drain level.
- With neither, the deficit alone. A `[model.evapotranspiration]` table without a rate,
  `[data.pet]`, soil reservoir or deficit would take no water, so it is refused.

The same rules hold for MODFLOW 6 and MODFLOW-NWT. Boussinesq has no evapotranspiration and
refuses the table. Lake cells receive no recharge: the lake gets its own rain through the lake
package ({doc}`exits/lakes`). The law and the surface of the package are on
{doc}`exits/drains-and-et`.

(forcing-runoff)=
## 8. Runoff is not recharge

The runoff, loaded by `[data.runoff]` or computed by the soil reservoir, never enters the
aquifer as a diffuse term. It enters the model, when it enters at all, as a volume per time:

$$
Q^\mathrm{ro}_k = \bar q^\mathrm{ro}_k\,A ,
$$ (eq-runoff)

where $\bar q^\mathrm{ro}_k$ is the catchment mean of the runoff, in m/s, put on
the periods by the rule of {ref}`forcing-coverage`, and $A$ the catchment area without the lakes.

- With a stream network, $Q^\mathrm{ro}_k$ is shared among the reaches by their length and
  routed downstream. A runoff written on a network wins over the loaded one, and the lakes then
  get no direct share, so the same water is not counted twice
  ({doc}`exits/streams-and-mover`).
- Without a network, a lone lake receives $Q^\mathrm{ro}_k$ whole, and several lakes each take
  the ground that drains to them first ({doc}`exits/lakes`).
- Without either, the runoff stays outside the flow and is added to the discharge of the
  catchment.

A lake also gets the catchment mean of the loaded rain and potential evapotranspiration as
open-water rates, unless it declares its own. The records of `[data.lake_inflow]` and
`[data.lake_withdrawal]` are put on the periods by the same rule, so
{toml}`run.outside_record` decides for a record that stops early. A blank day is no sample. When a calibration compares the simulated
discharge of a catchment with a gauge, the runoff left outside the flow is part of it
({doc}`time-alignment`).

(forcing-soil)=
## 9. The soil reservoir as a source of grids

With a soil reservoir ({toml}`model.soil`), the data layer loads rain and potential
evapotranspiration, and the reservoir computes three daily grids in mm/day: recharge, the
demand it could not meet, and runoff. They go through the rules of {ref}`forcing-coverage` and
{ref}`forcing-runoff`, so a daily step gives one value per day and a monthly step the mean of
the days of the month. A recharge written or loaded beside the soil is refused. A transient
soil run refuses a steady first period, since that period would hold the recharge of one day
only. The daily rules are on {doc}`soil-reservoir`.

## 10. ETP from the temperature

A `[data.pet]` section may name a {toml}`formula|data.pet.formula` instead of sources. The run
then loads `[data.temperature]` and computes the daily potential evapotranspiration on its
grid, in mm/day. The result takes the place of a loaded one, so the soil, the
evapotranspiration package, the exports and the figures read it the same way. `oudin` (Oudin et al. 2005) reads
the temperature and the extraterrestrial radiation $R_e$ of FAO-56 (Allen et al. 1998, eq. 21),

$$
E = \frac{R_e}{\lambda \rho}\,\frac{T + 5}{100} \quad \text{if } T + 5 > 0, \text{ else } 0,
$$ (eq-etp-oudin)

with $\lambda = 2.45$ MJ/kg and $\rho = 1000$ kg/m³. `hamon` (Hamon 1963) reads the
temperature and the day length $D$ in hours, by the CBM model of Forsythe et al. (1995),

$$
E = 29.8\,D\,\frac{e_{sat}(T)}{T + 273.2},
\qquad e_{sat}(T) = 0.611\,\exp\!\left(\frac{17.3\,T}{T + 237.3}\right).
$$ (eq-etp-hamon)

The day of the year is read from the date, so a leap year does not shift the seasons. The
latitude of each cell comes from its center in the CRS of the temperature grid.

## 11. A recharge scenario

A {toml}`scenario|data.recharge.scenario` table replaces the loaded recharge by its mean year,
month by month, repeated over the run. With `dry_years`, `repeat` and `start`, it puts
`repeat` dry years in a row from `start`, each equal month by month to the mean of the
`dry_years`. This is the test of consecutive droughts of Abherve (2022, section 5.3.5), who
took 1975 and 1976 as the dry years and 2 or 5 of them in a row. A loaded record that does
not hold the twelve months, or a dry year, is refused. A recharge formula gives one rate and
takes no scenario.

## Assumptions and limits

- **Constant within the period.** Rain, evapotranspiration and runoff are one value per period
  and per cell. Recharge is a flux set from outside and does not read the water table.
- **An irregular record has equal weights inside a period.** Only a record with one sample per
  equal step, per month or per year gives a time mean inside a period. A weekly record on
  monthly periods, or one with gaps, counts each sample once.
- **Aggregation by `last` exists for written series only.** A loaded record takes the mean.

## See also

- {doc}`time-alignment`: how observations are put on the periods.
- {doc}`soil-reservoir`: the daily balance that turns rain into recharge.
- {doc}`exits`: how water leaves the aquifer.
