# From a zone map to the cells

A property such as $K$ is one value, one value per zone (geology classes, bands, rings or
the zones of a file), or a map that holds its own value in each pixel. The solver needs one
value per cell and per layer. This page gives the rule that turns each of them into the cell
values, what that rule means for the conductivity, and a worked example. A property is
written under {toml}`model.K` and the other keys of `[model]`. The rule is in
`hydromodpy/model/properties.py`.

::::{dropdown} Notation of this page
```{hmp-notation}
k depth-factor cell-area zone-value zone-fraction samples cell-value
```
::::

(transfer-rule)=
## The rule

A parameter with one value is spread over every cell. A parameter that names zones
(`zones`, an entry of {toml}`model.zones` or `"geology"`) is mapped in three steps.

1. **Find the zones of the cell.** $F_{c,z}$ is the share of the area of $c$ that lies in
   zone $z$, among the area that lies in a zone. A vector map gives the exact area of each
   zone polygon in the cell. Any other source (a raster, bands, rings) is sampled with
   $n_s$ points per side of the cell. Each point takes the zone that contains it, and
   $F_{c,z}$ is the share of the points that fall in $z$. The `triangle` and `voronoi`
   engines cut their faces on the contacts. When the mesh names the zone of its cells,
   each named cell takes that zone whole, and the run stops if the mesh and the zone map
   agree on less than 99 % of these cells.
2. **Leave out what no zone covers.** An area, or a point, outside every zone of a map is
   left out of the count.
3. **Average, then scale with depth.** The value of the cell in layer $j$ is

$$
u_{c,j} = f(d_j)\,\sum_{z} F_{c,z}\,v_z ,
\qquad \sum_z F_{c,z} = 1 ,
$$ (eq-cell-value)

with $v_z$ the value of zone $z$ and $f(d_j)$ the depth factor {eq}`eq-depth-factor` at
the depth where the layer reads the profile, its middle unless told. A parameter with one
value $v$ gives $u_{c,j} = f(d_j)\,v$. The key `factor` multiplies the value, the zone
values or the map, so one number can be calibrated while the pattern stays.

A sampled $F_{c,z}$ is an estimate. Its resolution is $1 / n_s^2$ of the cell, so a zone
that covers less than that may get no point. $n_s$ is 8 unless
{toml}`samples|model.zones.<name>.samples` says otherwise. The same rule applies to every
property, $K$, $S_y$, $S_s$, $K_{22}$ or an angle. Every solver that reads properties gets
them from this rule. The Boussinesq solver has one layer, so a profile is read at the middle
of the column.

A zone of the map with no value in the parameter stops the run, with a message that names
the missing zones. A cell that no zone reaches gets $\sum_z F_{c,z} = 0$, so a value of zero,
and a zero $K$ on an active cell is refused.

(transfer-raster)=
## A map with a value per pixel

A parameter written with `map` reads an entry of {toml}`data.maps`. Each pixel holds a value
in the `unit` of the parameter, and the cell takes the mean of the pixels it covers.

1. **Read the pixels under the cell.** The cell is sampled on a lattice of points whose
   number follows the pixels, about two per pixel along a side of the median cell, between
   4 and 16 per side. Each point reads the pixel that contains it. The points are moved into
   the CRS of the map first, so a map in another CRS than the mesh is read where it lies and
   its pixels are never resampled. This works on any cell shape.
2. **Leave out what the map does not cover.** A point outside the map or on a nodata pixel
   is left out. A cell with no point left gets a value of zero, so an active cell outside
   the map is refused, with the name of the map.
3. **Average, then scale with depth.** `mean` is `arithmetic`, `geometric` or `harmonic`.
   A conductivity takes the geometric mean unless told, any other property the arithmetic
   mean. The geometric and harmonic means take positive values only, so a pixel at or below
   zero under a cell stops the run. The depth factor $f(d_j)$ then applies as for zones.

On a regular grid whose cells are the pixels of the map, each cell takes its pixel exactly.
The pixels of a map are not calibrated one by one. Its `factor` is the number to fit.

(transfer-conductivity)=
## What the rule means for the conductivity

{eq}`eq-cell-value` is an arithmetic mean weighted by area, the upper bound of the
equivalent conductivity of a cell cut by several zones. The harmonic mean is the lower
bound, and a random mix lies between {cite:p}`renard1997`. A cell that holds a thin layer
of low $K$ across the flow therefore conducts more in the model than in the ground.

Between two cells, the conductance {eq}`eq-conductance` joins the two cell values in
series. A contrast that follows the cell faces is represented in series. A contrast
inside a cell is represented in parallel.

(transfer-example)=
## A worked example

Three cells of a row, two zones, $v_A = 10^{-5}$ m/s and $v_B = 10^{-7}$ m/s, no depth
factor. The contact between the zones crosses the middle cell.

| Cell | $F_{c,A}$ | $F_{c,B}$ | $u_c$ by {eq}`eq-cell-value` | harmonic mean, for comparison |
|---|---|---|---|---|
| 1 | 1 | 0 | $1.0 \times 10^{-5}$ m/s | $1.0 \times 10^{-5}$ m/s |
| 2 | 0.5 | 0.5 | $5.05 \times 10^{-6}$ m/s | $1.98 \times 10^{-7}$ m/s |
| 3 | 0 | 1 | $1.0 \times 10^{-7}$ m/s | $1.0 \times 10^{-7}$ m/s |

For a flow along the row, across the contact, the middle cell conducts about 25 times
more than its harmonic mean. Refining the mesh at the contact, or aligning the cell
faces with it, removes the mixed cell.

```{eval-rst}
.. plot:: theory/figures/f2c_zones.py
   :alt: Nine square cells cut by a vertical zone boundary with their sample points, and the cell conductivity against the share of zone A.
   :caption: The example above, three rows of it. Left: the sample points of each cell
      (:math:`n_s = 8` per side, the default) take the color of their zone, and
      :math:`F_{c,A}` counts them. Right: the value of each cell (dots) lies on the
      arithmetic mean. The harmonic mean (dashed) is the value for a flow across the
      boundary. Look at the middle cells, :math:`5.05 \times 10^{-6}` m/s against
      :math:`1.98 \times 10^{-7}` m/s.
```

The two zones of the figure are two bands, written so:

```toml
[model]
K = { zones = "bands", values = { A = 1e-5, B = 1e-7 } }

[model.zones.bands]
x = [0.5]
names = ["A", "B"]
```

## Limits

- **Zones are averaged arithmetically.** Only a map of pixels has the three means.
- **A sampled share for a raster.** For a raster of zones and for bands and rings,
  $F_{c,z}$ is counted on $n_s$ points per side, not computed from the exact intersection.
- **The result depends on the grid.** A coarse structured grid and a fine irregular mesh mix
  the zones differently, so two runs that share a zone map do not share their cell values.
  Compare them on the same grid, or report the grid with the result.

## See also

- {doc}`../groundwater-flow`: the properties in the flow equation, and the depth factor.
- {doc}`../mesh`: the cells the values land on.
