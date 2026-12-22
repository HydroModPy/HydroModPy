# Solvers

{toml}`solver.name` picks the flow solver, `modflow6` when unset. Each table of
{toml}`transport` picks its own with `solver`. The options of each one are in
{doc}`parameters/solver` and {doc}`parameters/transport`, the equations in
{doc}`/theory/solvers`.

## Flow

```{hmp-registry} SOLVERS
```

## Transport and particles

```{hmp-registry} TRANSPORTS
```
