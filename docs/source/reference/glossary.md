# Glossary

The terms used on this site. Where a term has a key in the project file, its entry gives it.

```{glossary}
:sorted:

actual evapotranspiration
  The part of the {term}`potential evapotranspiration` that is really taken, limited by the
  water available in the soil. Abbreviated AET. The {term}`soil reservoir` computes it.

aquifer
  Rock or sediment saturated with water, which lets the water move and stores it.

aquifer thickness
  Depth of the modeled aquifer below the ground surface. It is an assumption, and the
  {term}`depth to water table` cannot exceed it.

  *In the file:* {toml}`model.thickness`.

baseflow
  The part of the river flow that comes from the aquifer. In the model, the water that leaves
  the aquifer at the ground and into streams, summed over the catchment.

BD TOPO
  The topographic database of the French national mapping agency (IGN). Its watercourses can
  serve as a {term}`mapped network`.

  *In the file:* {toml}`data.hydrography`.

calibration
  Tuning of the model parameters so that its results look like observations. A calibrated
  result is not, for that reason, validated (see {term}`validation`).

  *In the file:* {toml}`calibration`.

catchment
  Surface that gathers water toward a single exit point, the {term}`outlet`. HydroModPy draws it
  from the relief and the position of the outlet.

  *In the file:* {toml}`site.outlet`.

cell
  One polygon of the computation grid, a square on a regular mesh. The model computes one value
  per cell and per layer. The set of cells is the {term}`mesh`.

  *In the file:* {toml}`mesh.cell_size`.

conductance
  How freely a {term}`drain` passes water for a given rise of the water table, in m2/s. When
  none is written, it is derived from the {term}`hydraulic conductivity` of the cell, its area and
  the thickness of the drain bed.

  *In the file:* {toml}`model.drain`.

criterion
  A number that a {term}`calibration` drives toward its best value, over many
  {term}`trials <trial>`. The same number, only read, is a {term}`diagnostic`.

  *In the file:* {toml}`calibration.targets`.

depth to water table
  Distance between the ground and the {term}`water table`, in meters.

diagnostic
  A number that you read to describe a result or to compare two runs. It is not driven to a
  value by a search. See {term}`criterion`.

digital elevation model
  Map of the ground elevation on a regular grid. Abbreviated DEM.

  *In the file:* {toml}`data.dem`.

drain
  Condition that lets water leave the aquifer when the water table reaches its elevation, never
  the reverse. Drains are placed at the ground surface.

  *In the file:* {toml}`model.drain`.

ensemble
  A set of runs of the same model with different parameters or inputs. The spread between the
  runs shows how much a result depends on those choices. See {doc}`/understand/how-sure`.

equifinality
  Several different sets of parameters reproduce the observations about equally well. The
  calibration then cannot say which set is right. See {doc}`/understand/how-sure`.

excess
  A cell where the model puts a stream and the map has none. See {term}`valid`.

forcing
  What drives the model through time: the recharge, or the rainfall and the
  {term}`potential evapotranspiration` from which a {term}`soil reservoir` computes it.

gauge
  The station at the outlet of a catchment whose discharge the model is compared with.

  *In the file:* {toml}`site.gauge`.

groundwater
  Water that fills the pores of the ground below the {term}`water table`.

Hub'Eau
  The public web interface to French water data. HydroModPy can download measured discharge and
  groundwater levels from it.

  *In the file:* {toml}`data.discharge`, {toml}`data.groundwater_level`.

hydraulic conductivity
  How easily the subsurface lets water pass, written K, in m/s. It cannot be measured at the
  scale of a catchment, so it is calibrated.

  *In the file:* {toml}`model.K`.

hydraulic head
  Elevation of the water in the aquifer at a point. It is the unknown the model computes in each
  cell, and the {term}`depth to water table` is deduced from it.

  *In the file:* {toml}`model.initial`.

hydrograph
  Curve of the flow as a function of time.

indicative
  A {term}`reliability label`. The result was not fitted, and no test on unseen data backs it.

interfluve
  The higher ground between two valleys. The water table is deep under it.

intermittent flow
  A stream that flows for only part of the year. On the intermittence map: a cell that flows at
  some time steps of the year, not at all of them.

lockfile
  The file `hydromodpy.lock` of a project. It pins each input by checksum, so a run with
  `--frozen` reads the same data. `hmp lock` writes it. See
  {doc}`/understand/can-i-check-what-was-run`.

mapped network
  Streams drawn on a map. It is a reference to compare and calibrate against, and the flow
  solution does not read it unless reaches are built on it.

  *In the file:* {toml}`data.hydrography`.

mesh
  The set of {term}`cells <cell>` that cuts the model area. The word grid means the same
  thing when the cells are squares.

missing
  A cell where the map has a stream and the model puts none. See {term}`valid`.

MODFLOW 6
  The groundwater flow code of the United States Geological Survey (USGS), and the default
  solver. HydroModPy also runs MODFLOW-NWT, a Boussinesq solver and a linear reservoir.

  *In the file:* {toml}`solver.name`.

NSE
  Nash-Sutcliffe efficiency, which compares simulated and measured values. 1 is a perfect match,
  0 is the same as predicting the mean of the measurements, and a negative value is worse. The
  log variant computes it on the logarithms to give weight to low flows.

  *In the file:* {toml}`calibration.targets.<name>.metric`.

numerical check
  A {term}`reliability label`. An internal check of the computation, independent of any
  observation.

objective
  What a {term}`calibration` tries to reach, made of one or several {term}`criteria <criterion>`,
  each computed on an observation such as the stream network or the discharge.

  *In the file:* {toml}`calibration.targets`.

outlet
  Exit point of the catchment, where the flow is measured.

  *In the file:* {toml}`site.outlet`.

percent bias
  Volume gap between the simulated and the measured flow, as a percentage of the measured
  volume. Abbreviated PBIAS. It is positive when the model is too wet.

perennial flow
  A stream that flows all year. On the intermittence map: a cell that flows at every time step
  of the year.

persistence
  Share of the time steps during which a cell flows, over the whole simulation.

potential evapotranspiration
  Amount of water the atmosphere could take back from a soil well supplied with water.
  Abbreviated PET.

  *In the file:* {toml}`data.pet`.

provenance
  The record of what produced a result: the version of the code, the solver, the input files and
  their checksums. See {doc}`/understand/can-i-check-what-was-run`.

recharge
  Water that reaches the water table from the soil. It is written, read from a record or computed
  by a {term}`soil reservoir`.

  *In the file:* {toml}`model.recharge`, {toml}`data.recharge`.

reliability label
  One of three words that say how far a figure can be trusted: numerical check, calibrated and
  indicative ({doc}`/understand/reading-results`).

resolution
  The size of one {term}`cell`. A feature smaller than the resolution is not drawn.

  *In the file:* {toml}`mesh.cell_size`.

runoff
  Water that reaches the stream without passing through the water table.

  *In the file:* {toml}`data.runoff`.

scoring window
  Period over which simulated and measured values are compared. The years before it serve as
  {term}`spin-up`.

  *In the file:* {toml}`calibration.period`, {toml}`calibration.check_period`.

seepage
  Cell where the {term}`water table` reaches the ground and water leaves the aquifer.

seepage threshold
  Share of the mean recharge times the cell area that a cell must give back to count as seeping.
  Another threshold changes the network maps.

  *In the file:* {toml}`calibration.targets.<name>.seepage_threshold`.

SIM2
  Météo-France reanalysis on an 8 km grid. It supplies rainfall and
  {term}`potential evapotranspiration`.

  *In the file:* {toml}`data.precipitation`, {toml}`data.pet`.

simulated network
  Extension downstream, following the slope of the terrain, of the cells where the aquifer
  gives water back to the surface. It does not result from a hydraulic river computation.

soil reservoir
  Daily water balance of the soil. It fills with rain, empties by evapotranspiration and lets
  the surplus pass to the water table.

  *In the file:* {toml}`model.soil`.

specific yield
  Share of the rock volume that drains when the water table falls, written Sy, without unit. It
  sets how fast the water table empties and refills.

  *In the file:* {toml}`model.Sy`.

spin-up
  Start of a simulation that is not scored, while the initial state fades out.

  *In the file:* {toml}`run.spinup`.

steady state
  Computation where nothing changes with time.

  *In the file:* {toml}`run.regime`.

stress period
  Interval over which the {term}`forcing` is held constant. The solver may cut it into smaller
  time steps.

  *In the file:* {toml}`run.step`, {toml}`run.substeps`.

time step
  The interval the solver advances by. A {term}`stress period` holds one or several of them.

TOML
  The plain-text format of a project file.

transient
  Computation where the recharge and the water table vary from one period to the next.

  *In the file:* {toml}`run.regime`.

trial
  One run of the model with one set of parameter values, tried by a {term}`calibration`. A
  calibration runs many trials and keeps the best. The trials of a {term}`session` are numbered
  once, across its phases and restarts.

unconfined aquifer
  Aquifer whose top is not trapped under an impermeable layer: it rises and falls freely with
  the recharge. HydroModPy targets this type of aquifer.

uncertainty
  How far a result could be from the truth. See {doc}`/understand/how-sure`.

valid
  A cell where the simulated network and the mapped network both pass. With {term}`excess`
  and {term}`missing`, it gives the three classes of the confusion map.

validation
  A comparison of a model with measurements that the {term}`calibration` has not seen. See
  {doc}`/understand/what-validated-means`.

visible flow
  Least flow that a cell must carry to count as flowing on the network maps. It is a convention,
  1 L/s by default.

  *In the file:* {toml}`calibration.targets.<name>.visible_flow`.

water budget
  What enters the aquifer (recharge), what leaves it (drainage) and the change in storage. Its
  closure is a numerical check of the solver.

water table
  The top of the {term}`groundwater`: the level below which the ground is saturated. The model
  computes its elevation in every cell, as the {term}`hydraulic head`.

case
  One problem with an exact solution, in the validation grid. See {doc}`/theory/validation`.

run
  One execution of a project, kept in its own folder `runs/<name>/` ({doc}`outputs`).

  *In the file:* {toml}`run.name`.

run label
  One of four words read from a {term}`run`: failed, exploratory, calibrated or evaluated.
  Calibrated means its parameters come from a finished {term}`calibration`. Evaluated means it was
  also scored on days the calibration never saw.

session
  The record of one {term}`calibration`, the folder `sessions/<name>/`, with every
  {term}`trial` of it.

site
  The catchment a project models.

  *In the file:* {toml}`site.name`, {toml}`study.site`.

NANCON station
  The {term}`gauge` of the Nançon catchment, in Brittany, used by the examples.

  *In the file:* {toml}`site.gauge`.
```
