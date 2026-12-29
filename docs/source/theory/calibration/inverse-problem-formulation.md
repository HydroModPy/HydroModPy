# The inverse problem of a calibration

A calibration turns a question about the site, such as "which conductivity makes the model
reproduce the gauge and the mapped streams?", into the search for the minimum, or the root,
of one number computed from the model. This page writes that number down: the space the
search walks, the cost each target adds, the root a network target has instead of a
minimum, the likelihood of the one sampler, and what the width printed beside a value
means. The methods and the metrics, with the unit and the best value of each metric, are
listed in {doc}`../../reference/calibration-methods`.

## What the search walks

The file declares the parameters $\theta = (\theta_1, \dots, \theta_p)$, each with its
{toml}`bounds|calibration.parameters.<name>.bounds` $[a_i, b_i]$. The search does not walk
$\theta_i$ itself. It walks $y_i = g(\theta_i)$, on the
{toml}`scale|calibration.parameters.<name>.scale` of the parameter:

$$
g(\theta) = \theta \ \ \text{(linear)}, \qquad
g(\theta) = \log_{10}\theta \ \ \text{(log)}.
$$

Unless the file says otherwise, each quantity has its own scale. A conductivity spans several
decades, so it is walked on the log scale: a step of the search is then a factor on
$K$, not an increment. So are $S_y$, $S_s$, a thickness and a leakance. The other quantities are
linear. A quantity that can reach zero or below, such as
an angle of the K tensor, is walked as written. The calibrated problem is

$$
\theta^\ast = \arg\min_{\theta \in [a, b]} J(\theta),
$$

where $J$ is the cost defined below. Every evaluation of $J$ is one run of the model, with
the values of $\theta$ written in place of the keys of the project they name. A parameter
not listed keeps the value of the file. The
{toml}`prior|calibration.parameters.<name>.prior` of a parameter says where a method that
draws points puts them, evenly between the bounds or around their middle with the bounds at
three standard deviations.

## From targets to one cost

A target pairs a simulated quantity with what it is compared to: a series of a station, a
lake or a boundary against a loaded record or against values written in the file, the
simulated stream network against a mapped one, or a water balance against a gauge. Each
target $i$ has one metric, which gives a cost $c_i(\theta)$, always to be minimized. The
targets add up as

$$
J(\theta) = \sum_i \tilde w_i \; \frac{c_i(\theta)}{s_i},
\qquad \tilde w_i = \frac{w_i}{\sum_k w_k}.
$$

- $w_i$ is the {toml}`weight|calibration.targets.<name>.weight` of the target. A phase that
  writes its targets as `{ name = weight }` replaces the weights for that phase. Only the
  ratios of the weights matter.
- $s_i$ is 1 when the phase has one target, and for an efficiency, which is already a pure
  number. With several targets, a cost that has a unit is divided by the accuracy of its
  measurement, so that metres and cubic metres per second add up. The accuracy of a series
  is its {toml}`accuracy|calibration.targets.<name>.accuracy`, or else the standard
  deviation of the record. The one of a network is its validity length $V$
  ({eq}`eq-validity`).
- A metric whose best value is the largest, such as `nse`, is turned into the cost
  $1 - \text{score}$. The `rmse` and `mae` of a target with several stations pool their
  dated pairs, and every other metric is the mean over the stations.

A head target given by its coordinates reads the first active cell of its column, unless
{toml}`layer|calibration.targets.<name>.layer` names one ({ref}`mesh-top-active`).

Only the dated pairs inside the period of the target enter $c_i$.
{toml}`calibration.period` names the first and last dates that count, so the spin-up of the
model stays out of the cost at any time step, and a target or a phase can write its own.
{toml}`calibration.check_period` keeps other dates apart. Each trial is scored on them with
the same metrics, on the series it has already simulated, and $J$ never reads them.

A trial whose water budget is off by more than
{toml}`calibration.max_budget_error` counts as failed.

## A root, not a minimum

The two network metrics compare the simulated network with a mapped one through two mean
downslope distances: $D_{so}$ from the simulated network to the map, and $D_{os}$ back
({doc}`../downslope-distance`). Too low a conductivity leaves too much simulated stream and
$D_{so}$ large. Too high a conductivity leaves too little, and $D_{os}$ large. The balance
is where the signed residual

$$
J_s(\theta) = D_{so}(\theta) - D_{os}(\theta)
$$

changes sign. `distance_gap` scores $\lvert J_s \rvert$, but its zero is a crossing, not
the minimum of a smooth cost: the simulated network changes cell by cell, so $J_s$ steps
over zero instead of reaching it. The method `bisection` uses that. It sweeps the bounds on
the scale of the search, keeps the two neighbors where the sign changes, and halves that
interval until it is narrower than its `tolerance`, 1 per cent of the value by default on a
log scale. It never stops on the size of $\lvert J_s \rvert$, which may never get small.
The value it returns is the end of the final interval whose residual is the smallest.

With several targets that all have a sign, the residual is their weighted sum
$\sum_i \tilde w_i J_{s,i} / s_i$, and the bisection follows its change of sign. A map of
the whole network and a map of the permanent reaches can be two such targets. The value found is then a compromise where the two gaps
cancel, and it may balance neither map, so read the gap of each target.

What the root identifies is the ratio of the conductivity to the recharge, not $K$ alone,
as long as the drains take their conductance from $K$, and a search of $K$ is refused when they
do not. The argument is in {doc}`../downslope-distance`.

## The methods

A method proposes the next values of $\theta$ from the costs it has seen. It changes how the
minimum is found, never what is minimized. A search that names none gets `bisection` when it
moves one parameter and every target has a signed misfit, and `scipy_nelder_mead`
otherwise.

## The score of `da_mh_gp`

`da_mh_gp` is a sequential search: a Metropolis-Hastings chain that spends its runs around
the low-cost region. It reads each trial as a log-posterior

$$
\ln \pi(y) = \ln L(y) + \ln p(y) + \text{const},
$$

where $y = g(\theta)$ is the point in the space the search walks and $p$ the prior of the
parameters. A series target with a declared accuracy $\sigma$ gives the Gaussian
log-likelihood of independent errors, $-\tfrac12 \sum_t ((s_t - o_t)/\sigma)^2$, and a
network target gives $-\tfrac12 (J_s / V)^2$, one signed number whose accuracy is the
tolerance of the map. When a target has neither, the option `noise` reads the cost as an
RMSE, $\ln L = -\tfrac12 (J/\sigma_n)^2$. That form has no $n$: it scores the whole record
as one residual, so the spread of the chain follows $\sigma_n$ and measures no uncertainty
on the parameters.

A proposal $y' = y + \varepsilon$, with a Gaussian $\varepsilon$ of the width given by
`step`, is rejected when it leaves the box. Otherwise a Gaussian process
{cite:p}`rasmussen2006`, fitted to the log-posteriors already computed, screens it. A
proposal that passes the screen is then run through the model, which corrects the
acceptance so the chain targets $\pi$ and not the surrogate ({cite:t}`christen2005`, delayed
acceptance).

## The width beside a value

Every calibrated value is printed with a width, and the width never moves the value. For series, it comes from one more solve per parameter at the end of the search, which
{toml}`calibration.uncertainty` switches off. None of these widths is a posterior.

- **Series.** The simulated values are differentiated at the answer, which gives the
  sensitivity $X = \partial s / \partial \theta$ on the scale of the search. With the
  weights $W$ of the cost and $A = X^\top W X$, the covariance of the fitted values is
  $A^{-1} X^\top W S W X A^{-1}$, where $S$ holds the errors of each station, correlated in
  time as an AR(1) estimated on its residuals {cite:p}`hill2007,moore2005,white1980`. A
  metric that is not a weighted sum of squares (`kge`, `mae`, `reservoir`) is refitted on
  block-resampled residuals.
- **One parameter and signed gaps only.** As for a single stream network, the width holds the values where the signed gap stays within its accuracy,
  $V$ for a network, read between the trials already played. It is a tolerance of the map and not a confidence
  interval.

The slope is measured at the answer, so a width stops at the bounds of the search. One that passes
both bounds is not given. A parameter that no observation sees gets no width. The key
{toml}`calibration.fixed_range` names keys that are not fitted, with a plausible range, and
two more solves each say how far the fitted values would move across it.
{doc}`../../results/how-sure` says how to read each case.

## Limits

- A low cost does not identify a parameter on its own. Several parameter sets can reach the
  same cost, and a calibration on one target returns one of them.
- The weights of a multi-target cost are a modeling decision. Changing them changes which
  model is called the best.
- In a calibration by phases, each phase is conditional on the values the earlier phases
  froze. Its width does not carry their uncertainty.
- The observed data enter the cost only. A mapped network or a gauged record is never an
  input of the model it scores.

## See also

- {doc}`../downslope-distance`: the network criterion, its equations and its biases.
- {doc}`../../reference/calibration-methods`: every method and every metric.
- {cite:t}`abherve2023`: a calibration of catchment hydraulic properties on the stream
  network.
- {doc}`../bibliography`: the full list of cited references.
