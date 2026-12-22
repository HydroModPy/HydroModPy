# Notation

Every symbol of the theory pages, with its unit and the key that sets it. The tables are built
from one file, `docs/source/theory/symbols.yaml`, and each theory page shows its own rows of it.

## Conventions

- Lengths are in metres, times in seconds, and elevation is positive up.
- A flux into the aquifer is positive. The residual of the Boussinesq solver counts a loss as
  positive, and {doc}`its page <boussinesq>` says so.
- The soil reservoir works in mm and days.
- A symbol with an overbar, such as $\bar B$, is an average over the catchment. It is by area,
  unless the page says otherwise.
- A value of a project file may carry its unit, such as `"500 m"` or `"1 month"`
  ({doc}`/reference/parameters/grammar`).

## Space, time and heads

```{hmp-notation}
:groups: space
```

## The domain and its layers

```{hmp-notation}
:groups: domain
```

## Properties of the ground

```{hmp-notation}
:groups: ground
```

## Fluxes

```{hmp-notation}
:groups: fluxes
```

## Cells and their balance

```{hmp-notation}
:groups: cells
```

## The nonlinear solve

```{hmp-notation}
:groups: solve
```

## The mesh

```{hmp-notation}
:groups: mesh
```

## From a zone map to the cells

```{hmp-notation}
:groups: transfer
```

## The Boussinesq solver

```{hmp-notation}
:groups: boussinesq
```

## Forcing and time

```{hmp-notation}
:groups: forcing
```

## The soil reservoir

```{hmp-notation}
:groups: soil
```

## The exits of the aquifer

```{hmp-notation}
:groups: exits
```

## The descent and the distance between networks

```{hmp-notation}
:groups: descent
```

## Scores

```{hmp-notation}
:groups: scores
```
