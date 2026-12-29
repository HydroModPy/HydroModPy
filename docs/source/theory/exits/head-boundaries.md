# Heads: the sea, the rivers, the sides and a far water body

A fixed head takes the head of a cell out of the solution. The flux across the
cell becomes a result. HydroModPy uses it for the sea, for a river given as a
head, and for the sides of the model. A head written with a conductance is a general head: the
cell keeps its own head and exchanges with a water body further away.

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
({doc}`simulated-network` reads that share). HydroModPy does not build the RIV package. A river
that must exchange through a streambed is a stream network ({doc}`streams-and-mover`).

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

(heads-general)=
## A water body further away

A side of the model held at a head gives any amount of water. When the river, the lake or the
aquifer that sets the head is further away, {toml}`conductance|model.boundaries.<name>.conductance`
bounds the exchange:

$$
Q_n = C_n \, (h_\mathrm{far} - h_n) ,
$$ (eq-general-head)

in m³/s, positive into the aquifer when the water body is higher than the cell. This is the GHB
package of MODFLOW 6
([input guide](https://modflow6.readthedocs.io/en/latest/_mf6io/gwf-ghb.html)), and the flux is
stored as `budget_general_head`.

```toml
[model.boundaries.west]
value = "25 m"               # head of the water body
conductance = "1e-4 m2/s"    # of one cell of the side
```

For a water body at a distance $L$ from the side, Darcy's law gives $C = K \, w \, b / L$, with $w$ the
width of a cell along the side and $b$ the thickness of the aquifer. It is the conductance of one
cell, so it has to follow the size of the cells. The layers of a cell share it in proportion to
their thickness. The head may change with the period, as a fixed head does. The cells keep their
drain. A cell at the corner of two such sides exchanges with both. The key is refused on `ocean` and
`stream`, which are held at their head, and only MODFLOW 6 reads it.

## Limits

- **The sea is not a density model.** There is no interface between fresh and salt water, and no
  tide inside a period. The sea is a fixed head with the level of its period.
- **The sea cells are selected by their ground**, with no test of the connection to the sea.
- **A general head has no storage and no bottom.** It gives water as long as the cell is lower.
- **A river head is a fixed head** without a conductance. A river that exchanges through a bed is a stream network.
