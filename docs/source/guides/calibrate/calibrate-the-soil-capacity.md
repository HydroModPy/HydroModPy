# Calibrate the soil capacity

The soil capacity RU (the *réserve utile*) sets how much rain the plants take back, so it sets the
mean recharge. This page fits it on the discharge of a gauge, before K and Sy.

## What is compared

Over several years, the water that leaves the soil ends at the gauge, give or take the change of
storage. The target `mean_gap` is the gap between the two means, in m3/s:

$$
\text{gap} = \overline{R}\,A + \overline{Q}_{\text{runoff}} - \overline{Q}_{\text{gauge}}
$$

where $R$ is the recharge the soil computes, $A$ the area of the catchment and
$Q_{\text{runoff}}$ the runoff of the soil. A larger capacity gives more evapotranspiration and less
recharge, so the gap changes sign once and a bisection finds where. The shape of the hydrograph plays
no part, and MODFLOW is not solved.

## The file

The capacity needs three records: the daily rain and the daily potential evapotranspiration, which
feed the soil, and the gauged discharge, which is the target. You choose their sources in `[data]`.
HydroModPy takes none by itself, and it refuses {toml}`model.soil` without the first two.

```toml
[run]
mode = "calibration"
name = "nancon"
start = 2015-01-01
end = 2020-12-31
step = "1 month"
first_period = "transient"

[site]
name = "nancon"
gauge = "J001401001"
crs = "EPSG:2154"
conditioning = "breach"
resolution = "75 m"
outlet = [389285.910, 6816518.749]
snap_window = "150 m"
buffer = "10 %"

[data]
dem = "bdalti"
precipitation = "sim2"
pet = "sim2"
discharge = "hubeau"
hydrography = "bdtopage"

[mesh]
cell_size = "150 m"

[model]
thickness = "30 m"
K = "5e-5 m/s"
Sy = 0.05
Ss = 1e-5
drain = true
initial = "steady"

[model.soil]
capacity = "150 mm"    # used by a simulation, the calibration replaces it

[calibration]
name = "soil_then_aquifer"

[calibration.parameters.capacity]
bounds = ["50 mm", "300 mm"]

[calibration.parameters.K]
bounds = ["1e-6 m/s", "1e-3 m/s"]

[calibration.parameters.Sy]
bounds = [0.01, 0.15]

[calibration.targets.balance]
observed = "data.discharge"
metric = "mean_gap"

[calibration.targets.streams]
observed = "data.hydrography"
metric = "distance_gap"

[calibration.targets.discharge]
observed = "data.discharge"
metric = "nse_log"
period = [2016-01-01, 2018-12-31]
check_period = [2019-01-01, 2020-12-31]

# The volume of water, on the balance of the gauge.
[[calibration.phases]]
name = "soil"
parameters = ["capacity"]
targets = ["balance"]

# K on the mapped streams, with the capacity just found.
[[calibration.phases]]
name = "conductivity"
after = "soil"
parameters = ["K"]
targets = ["streams"]
regime = "steady"

# Sy on the shape of the hydrograph.
[[calibration.phases]]
name = "storage"
after = "conductivity"
parameters = ["Sy"]
targets = ["discharge"]
method = "grid"
max_trials = 7
```

A source may also be a file of yours, such as `precipitation = "data:rain.nc"`. The keys of each
source are under {toml}`data.precipitation` and {toml}`data.pet`.

## Check it, then run it

```bash
hmp check project.toml
```

`targets` says what each target compares and `recharge` names the rain and the potential
evapotranspiration that make the recharge:

```text
targets   balance    mean_gap of the mean recharge and runoff against the mean of data.discharge (hubeau), over the calendar years gauged at 90 %
          streams    distance_gap of the simulated streams against data.hydrography (bdtopage)
          discharge  nse_log of the simulated discharge against data.discharge (hubeau)
recharge  computed by model.soil from data.precipitation (sim2) and data.pet (sim2)
```

To fit the capacity alone, end after its phase:

```bash
hmp run project.toml --set 'calibration.last_phase="soil"'
```

The same command without `--set` then fits K and Sy. It writes another session,
`soil_then_aquifer_v2`, and does not compute the trials of the soil again.

## Read the result

`sessions/soil_then_aquifer/report.md` gives the capacity and its width, in metres. This
file gives 0.187, so 187 mm, between 164 and 209 mm, after 12 trials.

The width comes from the error of the mean discharge alone, 5 % unless you write
{toml}`accuracy|calibration.targets.balance.accuracy`. The errors of the rain and of the potential
evapotranspiration are not in it, so the real doubt is wider.

- Compare the value with the soil map of your site. {doc}`../../theory/soil-reservoir` cites 100 to
  200 mm on the schist and granite of Brittany. When yours is far from it, look at the rain, the
  potential evapotranspiration and the gauge first.
- Move the years with {toml}`period|calibration.targets.balance.period` and look at the value again.
  On this catchment, 2016 to 2020 gives 215 mm where 2015 to 2020 gives 187 mm.
- When no capacity between the bounds closes the balance, the search is refused with `E602`. Widen
  the bounds only if the soils of your site allow it, else check the records.

## What it assumes

- **The catchment is closed.** Pumping, a water transfer or a flow under the divide enters the gap,
  and the capacity takes the blame.
- **The storage of the aquifer ends where it began.** Take several years. Only the calendar years
  gauged on 90 % of their days count, {toml}`gauged_share|calibration.targets.balance.gauged_share`.
- **The water table does not evaporate.** MODFLOW takes that water later, where the water table is
  shallow. The target does not see it, so the capacity comes out somewhat too large and the
  simulated discharge somewhat too low.
- **The capacity is effective.** It takes in the bias of every record, so it is no measure of the
  soil.

## Why before K and Sy

The capacity sets the volume of water, and K and Sy set how it is spread in time and space. Fitted
together on one hydrograph, an error on one is paid by another. The discharge still serves twice
here, for its mean and then for its shape, so the file keeps two years apart with
{toml}`check_period|calibration.targets.discharge.check_period`. The balance reads every year of
the run, these two included, so they test the shape and not the volume.

## See also

- {doc}`write-calibration-phases`: other shapes of phases.
- {doc}`../../theory/soil-reservoir`: the equations of the soil and its limits.
