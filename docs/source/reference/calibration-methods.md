# Calibration methods and metrics

## Methods

{toml}`calibration.method` takes a name of this table, or a table `{ name = ..., ... }` with the
options of the method, listed here with their defaults.

```{hmp-registry} METHODS
```

## Metrics

A target scores a simulated series or network against a record with one of these, set by
{toml}`calibration.targets.<name>.metric`.

```{hmp-registry} METRICS
```
