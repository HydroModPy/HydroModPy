# Validation

Each case below is a problem with an exact solution. It is written once, and
every solver and mesh that accepts it plays it. A case is played at a cell size h and at h / 2,
which gives the order of convergence p = log2(e(h) / e(h / 2)), where e is the main error of the
case.

A case fails when an error at h is over its limit, when the water balance is off by more than the
budget limit, or when p is under the least order the case declares. A limit is set to twice the
error measured when the case was written, unless a comment in the case file gives a reason.

In the table, a cell is the main error divided by its limit, so a value under 1 passes, followed
by p when it is measured. An empty cell is a pair that the case does not name. The numbers are
the last recorded run of `python -m validation_cases.run_cases --write`.
{doc}`/understand/what-validated-means` says what such a check proves and what it does not.

```{hmp-validation}
```
