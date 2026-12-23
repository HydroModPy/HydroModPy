# Fixed heads: the sea, the rivers and the sides

A fixed head takes the head of a cell out of the solution. The flux across the
cell becomes a result. HydroModPy uses it for the sea, for a river given as a
head, and for the sides of the model.

::::{dropdown} Notation of this page
```{hmp-notation}
head cell fixed-head sea-level sea-cells
```
::::

(heads-law)=
## The law

A fixed head takes the cell out of the solution in every layer and every period:
$h_n = h^\mathrm{bc}$, the value that the boundary ({toml}`model.boundaries`), or its record,
gives for the period. This is the CHD package of MODFLOW 6
([input guide](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-chd.html),
{cite:p}`langevin2017`) and of MODFLOW-2005 {cite:p}`harbaugh2005`.

The flux across the cell is stored in the budget as `constant_head`, and the
share of it that crosses a river cell as `constant_head_stream`
({doc}`simulated-network` reads that share). HydroModPy builds neither the GHB nor
the RIV package, so a fixed head is never a conductance-limited exchange. A river
that must exchange through a streambed is a stream network
({doc}`streams-and-mover`).

(heads-sea)=
## The sea

The sea cells are the cells of the model domain whose ground is not above the highest sea level
of the run:

$$
\mathcal{C}_\mathrm{sea} = \{\, n \in \text{domain} : z^\mathrm{dem}_n \leq \max_t h_\mathrm{sea}(t) \,\} .
$$ (eq-sea-cells)

A cell below that level far inland is in the set: the code does not test the connection to the
sea. MODFLOW 6 and MODFLOW-NWT hold the same cells. The drains stay on the other cells. The
level is the value of `[model.boundaries.ocean]`, or comes from `[data.sea_level]` through
{toml}`level|model.boundaries.<name>.level`. `"mean"` holds the mean of the record over the whole
run. `"record"` takes the mean of the record on each period, and a steady period takes the mean of
the whole record.

(heads-rivers)=
## The named heads and the sides

A table of `[model.boundaries]` with another name than `ocean` or a side holds the cells of the
mesh group of that name, or of the group {toml}`model.boundaries.<name>.cells` names. The name
`stream` is the river head. A side boundary (`west`, `east`, `north`, `south`) is the cells
along one side of the model. A cell that falls in two sets keeps the strongest claim, the sea
before a named head, a named head before a side. One CHD package carries them all, and the run
tells a river head from a sea head by the cells. The share of the constant-head flux that
crosses river cells is stored apart ({doc}`simulated-network`).

```toml
[model.boundaries]
ocean = 0.0
east = 12.0
```

## Limits

- **The sea is not a density model.** There is no interface between fresh and salt water, and no
  tide inside a period. The sea is a fixed head with the level of its period.
- **The sea cells are selected by their ground**, with no test of the connection to the sea.
- **A river head is a fixed head.** A river that exchanges through a bed is a stream network.
