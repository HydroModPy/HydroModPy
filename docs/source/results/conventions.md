# Conventions of a run

A run stores numbers. This page says how to read them.

## A date reads the period that holds it

A run has one value per {term}`stress period`, and each period is stamped with its end. In a
monthly run that starts on 2000-01-01, January is stamped 2000-02-01. A date `t` reads the period
`(start, end]` that holds it, so a date equal to a stamp reads the period that the stamp closes.
The first date of the run belongs to the first period.

| `time =` | Period read | Stamp of the value |
|---|---|---|
| `"2000-01-01"` | January 2000 | 2000-02-01 |
| `"2000-01-15"` | January 2000 | 2000-02-01 |
| `"2000-02-01"` | January 2000 | 2000-02-01 |
| `"2000-02-02"` | February 2000 | 2000-03-01 |

A head is the state at the stamp. A flux is the mean over the period. So a date inside a period
reads the state at the end of that period. A date outside the run is refused. The words `first`
and `last` also work.

A stamp read as a label is easy to misread. In a series indexed by the stored times, the row
2002-11-01 is October 2002.

## Windows

Two kinds of window exist, and they do not keep the same periods.

An export with a `period` keeps every stress period that overlaps the two dates. A score or a
calibration target with a `period` counts both days as included. It keeps a flux when its whole
period lies inside the window, and a state such as a head when the end of its period does.

## Signs

Every per-cell flux whose name starts with `budget_` is positive when water enters the aquifer and
negative when it leaves, for every solver. A drain flux is negative and a recharge is positive. A
storage term is positive when the aquifer takes water out of its storage. Fields named as an
outflow, such as `drain_outflow` and `groundwater_release`, are positive when water leaves.

The table `budgets` splits each term in `flux_in` and `flux_out`, both positive. Its column
`zone_id` says which store the row speaks of. The zone `catchment` is the delineated catchment and
`domain` is the whole model, which is larger when the mesh takes a margin around the catchment.
Only the `catchment` rows compare with a gauge at the outlet.

In a project file, the rate of a well is signed like the budget, so
{toml}`model.wells.<name>.rate` is negative when the well pumps. A rate whose name says its
direction, such as {toml}`model.lakes.<name>.withdrawal`, is a positive magnitude.

## Names

The simulated discharge of the whole catchment has the station `catchment` in the table
`timeseries`. A zoned property cannot call one of its zones `catchment`, because the word names a
uniform value. The measurements a run used are kept apart, in its table `records`, with the code
of their station.

## Counting

Layers, periods and cells are counted from 0, and layer 0 is the top one. The reaches of a routed
stream network are counted from 1, as in the TOML.

## Units

Everything is stored in SI units. The column `unit` of a table and the attribute `units` of a
field say which, for instance `m3 s-1`, `m` or `1` for a number without unit. Figures convert to
the units a reader expects, such as mm per day.

A date in the run, the periods and the alignment of records are described in
{doc}`/theory/time-alignment`. The fields and tables of a run are listed in
{doc}`/reference/outputs`.
