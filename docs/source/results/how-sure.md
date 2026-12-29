# How sure is the model?

No groundwater model is certain. This page says where the doubt comes from, what HydroModPy
reports about it, and how to read a width.

## Where the doubt comes from

The inputs carry errors, the recharge, the relief, the mapped streams and the gauge. A model is no
more precise than them.

The parameters are not measured at the scale of a catchment. K and Sy come from a
{term}`calibration`, and several pairs can fit about as well. This is
{term}`equifinality`. In example 13 fitting both on the discharge alone leaves such pairs, so K is
fixed on the mapped streams first and Sy on the discharge after.

The structure is a simplification, one layer, one K, a monthly period. Two different
simplifications can both look right.

## What a calibration reports

After the search, one more solve per parameter moves it by one step around the answer
({toml}`calibration.uncertainty`, on by default). The session writes a `report.md` that gives each
value with a low and a high, and sentences about them. The width means something different
depending on what was fitted.

On a stream network, the width is a tolerance. It holds the values whose streams stay within the
accuracy of the map, read between the trials of the search. In example 13 K is 8.7e-5 m/s and the
report gives 3.4e-5 to 2.5e-4 m/s for a map accurate to about 300 m. It is no probability.

On a series scored by `rmse`, `nse` or `nse_log`, the width is a 95 % interval from the slope of
the simulated values around the answer. It treats the whole misfit, model error included, as random
noise that is correlated in time. In example 13 Sy is 0.033 and the report gives 0.018 to 0.049.
K is held fixed during this phase, so this interval is narrower than what is really known.

On a series scored by another metric, the residuals are resampled by blocks and the fit is redone,
and the width runs from the 2.5 to the 97.5 percentile.

A width never leaves the bounds of the parameter, because no trial was played outside them. When it
reaches one bound, it stops there and the report says that nothing limits that side. When it would
pass both, the parameter gets no width: the data do not place it between its bounds. This happens
when the simulated values hardly move with the parameter, and often when the search stopped far
from a good fit. Look then at the cost before anything else, and give the search more trials.

A parameter on a bound of its range gets no width, and neither does one that the data do not see,
alone or in a combination with others. When two parameters are strongly correlated (0.8 or more),
the report says that the data do not separate them and keeps both widths, so read them together. A
wide interval and a narrow one both assume that the structure of the model is right. A narrow one can
also come from data that only look precise.

The report also gives the values of every trial that cost at most 10 % more than the best one
({toml}`calibration.report.good_cost_share`). It solves nothing more, since these trials were
played anyway. The range holds only values the search tried, so values outside it may be as good.
A search that went straight to its answer gives a short range, and that is no proof. When the best
cost is close to zero, 10 % of it is almost nothing, and the range says little.

A search from several starts ({toml}`calibration.starts`) shows whether there is a second answer.
No width around the first one can show it.

To see how much an assumed value matters, give its plausible range in
{toml}`calibration.fixed_range`. Two more solves then say how far the fitted values would move.

The report also warns, for instance when the mapped network does not close on its own cells inside
the catchment. Read that section before the values.

## Searching with more than one answer

Some search methods give a sample of values. The figure `parameter_values` draws its histograms,
and `parameter_costs` draws the cost of each trial against each parameter. The methods are listed
in {doc}`/reference/calibration-methods`.

## Runs that differ

A campaign that runs a project with several parameters or inputs gives a table of runs. The figure
`ensemble_band` draws their median and the 10 to 90 % band for one series. The band shows the
spread of the runs you chose, so it is a lower bound of the doubt. The measure is drawn over the band
only when every run reads the same record, so a campaign over several sites has none.

## Reading a result with the doubt in mind

Ask first what was calibrated, since that part is expected to look right. Ask next whether other
parameters would fit as well, and what the model leaves out ({doc}`../start/what-it-computes`). A difference
between two scenarios with the same assumptions is usually more robust than either of them alone.
Then ask what was tested ({doc}`what-validated-means`).
