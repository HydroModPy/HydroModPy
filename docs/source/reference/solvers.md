# Solvers

{toml}`solver.name` picks the flow solver, `modflow6` when unset. Each table of
{toml}`transport` picks its own with `solver`. The options of each one are in
{doc}`parameters/solver` and {doc}`parameters/transport`, the equations in
{doc}`/theory/solvers`.

## Flow

```{hmp-registry} SOLVERS
```

### What each one reads

A key a solver does not read is refused before the run, with the solvers that read it.

```{hmp-registry} CAPABILITIES
```

## Transport and particles

```{hmp-registry} TRANSPORTS
```
