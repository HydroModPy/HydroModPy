# What "validated" means here

*Validated* has a narrow meaning here. Four kinds of evidence answer four different questions.

| Evidence | The question it answers | What it does not answer |
|---|---|---|
| Numerical verification | Does the code solve the equations it claims to solve? | Whether the equations describe your catchment. |
| Calibration | Can the parameters be tuned to reproduce the observations? | Whether the model predicts what it was not tuned on. |
| Validation | Does the calibrated model reproduce measurements it has not seen? | Whether it holds under conditions unlike all those tested. |
| Peer review | Have independent experts found the method sound? | Whether a given run is right. |

## Numerical verification

A validation case is a problem with a known solution, written once. It builds a model for a cell
size h, and each solver and mesh that the case names plays it at h and at h / 2. The order of
convergence is

```{math}
p = \log_2 \frac{e(h)}{e(h/2)},
```

where {math}`e` is the main error of the case. The method follows Roache (1998), *Verification and
Validation in Computational Science and Engineering*, chapter 5. A case fails when an error at h
is above its limit, when the water budget is off by more than 0.01 % (a case can set its own
budget limit), or when the order is below
the one the case declares. Some cases declare none, for instance when the scheme is exact up to
the closure of the solver, and they say why.

A limit is twice the error measured when the case was written, with a floor of 1e-6 m on a head.
So a case that passes says that the error has not doubled since then. It does not say that the
error is small for your purpose.

The matrix of cases against solvers, with each error over its limit and each order, is generated in
{doc}`/theory/validation`. Problems without a closed form, such as published lakes and streams,
manufactured solutions and synthetic calibrations, are tests of their own. The continuous
integration plays a fast part, and a nightly job plays every case. To play them on your machine,
run `python -m validation_cases.run_cases`.

## Calibration

A calibration adjusts parameters until results look like observations. The agreement with those
observations is what it looked for and is no independent evidence.

## Validation

A validation compares the model with measurements that the calibration did not use. This is the
test that counts for a prediction. A target of a calibration can set
{toml}`calibration.targets.<name>.check_period`, days that are scored and never fitted. Example 13
keeps the year 2002 for this and scores it beside the fitted period. It is one year on one
catchment, so it is a first test and no general proof. Studies that used HydroModPy are in
{doc}`/about/applications`.

## Peer review

The two-stage calibration that uses the stream network is published {cite:p}`abherve2023`, and so
is the technical note of the toolbox (Gauvain et al., 2026, *Hydrology and Earth System Sciences*,
30, 5571-5592), which describes version 1.0
of the code. The later code was not part of that review. A published method does not make a run
right.

## The label of a run

Every run has a {term}`run label`, computed each time it is read.

| Label | Meaning |
|---|---|
| failed | The run never completed. A solve that does not converge ends here. |
| exploratory | It completed. Nothing says that its parameters are right. |
| calibrated | Its parameters come from a finished calibration. |
| evaluated | Calibrated, then scored on days the calibration never saw. |

A trial that you promote by hand is exploratory. A run written by a version with a known defect in
what it holds goes back to exploratory. The label comes with its reason. A water budget off by
more than 1 % and a parameter that ended on a bound are written beside it and do not change it.
Example 04 is exploratory and the run kept by example 13 is evaluated.

The figures of a run carry the label in their footer. The badges of {doc}`reading-results` are a
guide to reading one figure, so a *calibrated* run can hold an *indicative* map. If a decision
depends on a result, ask for a validation on data the calibration did not see.
