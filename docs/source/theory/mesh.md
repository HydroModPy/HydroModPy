---
run: example-04-run
---

# The mesh

The solver does not see the DEM. It sees cells, each with one top, one bottom and one center.
This page explains how the code builds these cells from the DEM and how it checks them.

:::{note}
MODFLOW 6 reads every grid as a DISV grid, and this page follows it. MODFLOW-NWT and
Boussinesq read one engine each, and Boussinesq ignores the top sampling of {ref}`mesh-top`.
The use of the cells by the solvers is on {doc}`solvers`, the XT3D terms on
{doc}`solvers/xt3d-on-irregular-disv-meshes`. The code is in `hydromodpy/mesh/`.
:::

## The chain in one list

The code builds the cells in this order.

1. The top from the DEM $Z$, the bottom from the depth model.
2. A planar mesh from the engine of {toml}`mesh.engine`: squares ({ref}`mesh-structured`),
   triangles ({ref}`mesh-triangle`) or Voronoi cells ({ref}`mesh-voronoi`). The planner first
   cleans the lines the mesh follows and smooths the outline of the catchment
   ({ref}`mesh-cleanup`), and the last two engines follow a size field ({ref}`mesh-size`).
3. One top ({ref}`mesh-top`) and one bottom per cell.
4. A check of the thickness ({ref}`mesh-acceptance`), then the layers ({ref}`mesh-layers`).
5. The export to MODFLOW 6 as a DISV grid. A cell with no valid top or bottom is inactive.

A fourth engine, `catchment`, makes one cell of the whole catchment for the linear reservoir.

| Engine | Cells | Center | Connections | Lines it follows |
|---|---|---|---|---|
| `regular` | squares, one per DEM pixel or larger | cell center | orthogonal | rivers as chains of cells, contacts and shores as staircases |
| `triangle` | triangles | mean of the vertices | not orthogonal, XT3D set by {toml}`solver.xt3d` | rivers, contacts and shores as edges |
| `voronoi` | polygons | the generator | orthogonal | rivers as chains of cells, contacts and shores as faces |

::::{dropdown} Notation of this page
```{hmp-notation}
cell cell-area conductance domain domain-area dem pixel counts edge-lengths size-global
size-interface interface-distance distance-interface size-field size-background size-outside
term-slope extent size-slope seed connection normal nonortho pixels-cell min-pixels spike
bmin cell-top centroid-sample gap gap-cells gap-size face-length crossing-distance
bisection-offset
```
::::

(mesh-structured)=
## 1. The regular engine

With no `[mesh]` section, or with `engine = "regular"` and no {toml}`mesh.cell_size`, the
cells are the pixels of the top raster and take their values with no interpolation:

$$
z_{\mathrm{top},ij} = Z_{ij}, \qquad N_S = n_{\mathrm{row}}\, n_{\mathrm{col}}, \qquad
a_{ij} = \Delta_x \Delta_y .
$$

A nodata pixel makes its cell inactive, and $N_S$ counts that cell too. A coarser
{toml}`mesh.cell_size` gives $\operatorname{round}(L_x/\ell_g)$ cells along an extent $L_x$.
The code resamples the top and the bottom with a bilinear rule. With a zonal statistic
({ref}`mesh-top`), a cell that covers two DEM pixels or more takes the zonal top instead. A
size finer than the DEM pixel is refused. {toml}`mesh.shape` gives the rows and columns
instead of a size.

The engine does not grade its cells, so a mesh finer along the rivers needs the `triangle` or
the `voronoi` engine. A river is the chain of cells its line crosses. A contact or a shore
becomes a staircase of faces. A barrier takes the faces whose two centers its line separates.
MODFLOW-NWT reads this grid as a DIS grid.

(mesh-size)=
## 2. The lines and the size field

(mesh-cleanup)=
### Cleaning the lines

Rivers, lake shores and geology contacts come from different sources, so they often miss each
other by a few meters or carry tiny holes and repeated vertices. The contacts of a vector
geology map are first noded on a grid of one millimeter, because a reprojection moves a T
corner a few nanometers off the edge it sits on, and the two zones then share only a point.
Then the planner cleans the domain and the line families of {toml}`mesh.families`, at a
tolerance of a tenth of a DEM pixel. It leaves a triangulation read from a file as it is. It
drops the holes smaller than the square of the local cell size. It merges close vertices but
keeps the line ends and the vertices another line holds. It cuts back a river or contact end
that runs along another line, and it snaps a line end onto a line it almost touches.

The delineated catchment is the outline of a pixel mask, so it is a staircase. The planner
smooths it for the `triangle` and `voronoi` engines, and only where the mesh follows the
outline: with {toml}`mesh.families.watershed_boundary` at `face`, or when {toml}`site.extent`
makes the domain the catchment or its buffer. It cuts each corner of a step at half a pixel,
then simplifies the line with a tolerance of half a pixel (Douglas-Peucker). A corner between
two edges longer than two pixels belongs to the shape and stays. The end of a river, the end
of a barrier, a vertex of a lake shore and the declared outlet that touch the outline stay on
it, so the outlet keeps its place. If the smoothed polygon is not valid, the outline stays a
staircase.

### The size field

The `triangle` and `voronoi` engines mesh under one size field $\ell(\mathbf{x})$, the wanted
cell size on the DEM grid. For every engine, a size is the side of the square that has the mean
area of a cell ({ref}`mesh-budget`). The background size $\ell_g$ is {toml}`mesh.cell_size`, or
the DEM pixel when unset. Each refined line or zone adds a term. For the rivers, the size is
$\ell_s$ = {toml}`mesh.rivers.cell_size` on the line, the DEM pixel when unset, and grows back
to $\ell_g$ over the distance $\xi_s$ = {toml}`mesh.rivers.band`, $2\,\ell_g$ when unset. So
rivers that the mesh follows are refined to the DEM pixel unless a size is written.
{toml}`mesh.rivers.by_order` writes one size per Strahler order of the traced network in place of
`cell_size`, for finer cells on the headwaters than on the main river. A size under the DEM pixel
gives cells of one pixel, because the ground is not known below it. The channel keeps its own width,
{toml}`width|model.streams.<name>.width`, in the conductance of the bed. Lake shores
({toml}`mesh.lakes`), wells ({toml}`mesh.wells`) and zones ({ref}`mesh-refinement-zones`) are
other terms. The field reads

$$
\ell(\mathbf{x}) = \min\Bigl(\ell_b(\mathbf{x}),\ \min_k\bigl[\ell_{s,k}
+ \sigma_k\, \xi_k(\mathbf{x})\bigr]\Bigr),
$$ (eq-mesh-size)

where $\xi_k$ is the distance to line $k$ and
$\sigma_k = \min\bigl((\ell_g - \ell_{s,k}) / \xi_{s,k},\ \sigma_{\max}\bigr)$ its growth per
meter. The field never goes below the DEM pixel $\Delta$. The background $\ell_b$ is $\ell_g$
in the catchment and grows outside to $\kappa\,\ell_g$, with $\kappa$ =
{toml}`mesh.outside_factor`, over at least {toml}`mesh.transition_distance`. Since
$\sigma_{\max}$ = {toml}`mesh.max_slope` bounds every term, two neighboring cells differ in
size by a ratio of at most about $(1 + \sigma_{\max}/2)/(1 - \sigma_{\max}/2)$, which is 1.67
for the default 0.5. A smaller slope gives a smoother mesh and more cells. A triangulation read
from a file ignores the field.

```{eval-rst}
.. plot:: theory/figures/mesh_size_field.py
   :alt: The cell size around a river, in plan and against the distance to the river.
   :caption: Left: the field around a river (white) in a catchment (dashed). Right: the size
      against the distance to the river. A band of 20 m asks for a slope of 2, and the
      field holds it at 0.5.
```

(mesh-refinement-zones)=
### Refinement zones drawn by a field

A refinement zone meshes one region at its own {toml}`cell_size|mesh.zones.cell_size`. Each
`[[mesh.zones]]` table draws it in one of three ways: a vector layer
({toml}`polygon|mesh.zones.polygon`), the ground less than
{toml}`above_stream|mesh.zones.above_stream` above the stream, or the cells where a field of an
earlier run passed a threshold ({toml}`run|mesh.zones.run`, {toml}`field|mesh.zones.field`,
{toml}`below|mesh.zones.below` or {toml}`above|mesh.zones.above`). The zone is a term of the
size field. The size grows back to the background over {toml}`buffer|mesh.zones.buffer`,
$2\,\ell$ when unset, at $\sigma_{\max}$ at most. The `regular` engine ignores the zones.

The height above the stream is the height of a pixel above the first stream pixel it drains to
(HAND, {cite:p}`nobre2011hand`). The code fills the depressions of a copy of the DEM by a
priority flood {cite:p}`barnes2014priority`, seeded on the streams and on the edge of the grid.
Then each pixel follows the steepest descent of that copy to the first stream pixel, and takes
its height on the raw DEM. The streams are the network traced from the DEM with the threshold
of {toml}`site.streams`. A mapped network never enters. A pixel below its stream gets 0, and a
pixel whose path leaves the grid with no stream gets no height.

The two fields of a run are `water_table_depth` and `seepage`. A first run on a coarse mesh
gives them, and the second mesh refines where the field passed the threshold at any time. The
minimum over time is compared to `below` and the maximum to `above`, so the seepage front of a
wet winter counts even when the run ends in summer.

```toml
[mesh]
engine = "voronoi"
cell_size = 75.0

[[mesh.zones]]
above_stream = "2 m"
cell_size = 25.0
```

(mesh-gap)=
### The gap between face lines

A cell larger than the space between two lines it has to follow cannot follow both. So the
face lines (lake shores, barriers, contacts, the catchment boundary) and the domain outline add
a term. At each point of a line, the gap $e$ is the distance to the nearest point of another
line. The same line counts as another when the way along it is more than twice the straight
distance. So a narrow lake arm makes a gap, and so does a corner sharper than 53 degrees, but a
right-angle junction makes none. The planner sizes the chord of a gap inside the domain as

$$
\ell_e = \max\bigl(e / n_e,\ \Delta\bigr),
$$ (eq-gap-size)

where $n_e$ = {toml}`mesh.gap_cells` is the number of cells across, 2 by default and 0 to
switch the term off. After rounding, a gap holds $n_e$ to $1.19\,n_e$ cells. The rivers stay
out, because a river is a chain of cells. On a generated Voronoi mesh with lakes, only the
shores the faces follow count.

(mesh-triangle)=
## 3. The triangle engine

The `triangle` engine builds a constrained Delaunay triangulation of $\Omega$ with Gmsh
{cite:p}`geuzaine2009gmsh` under the size field. Rivers, contacts, shores and barriers are
edges, so no triangle holds two zones, and the cells of a river are the triangles on one bank.
The center of a triangle is the mean of its vertices, so a connection has an angle
({ref}`mesh-angle`), and MODFLOW 6 turns XT3D on by default. A written {toml}`solver.xt3d`
wins. Gmsh does not give the same triangulation to the bit across builds.
{toml}`mesh.path` reads an existing triangulation instead.

Gmsh reads a size as the length of an edge, so the engine multiplies each size it gives to Gmsh
by a factor measured for the algorithm ({toml}`mesh.algorithm`): 1.62 for `delaunay`, 1.58 for
`meshadapt` and 1.52 for `frontal`. The key {toml}`mesh.triangle.edge_per_cell` gives another one. A triangle then has an edge about 1.5 times longer than
{toml}`mesh.cell_size`, and the count follows $A_\Omega/\ell^2$ ({ref}`mesh-budget`). When the
request has a size field, the planner also resamples the lines on it, because Gmsh keeps every
vertex it receives. The corners of the barriers stay fixed vertices. With lines in the request,
Gmsh still adds cells around them, at the bends and at the confluences, so the count stays
above the integral of the size field.

(mesh-voronoi)=
## 4. The Voronoi engine

A cell of the `voronoi` engine is the Voronoi (PEBI) cell of a generator $\mathbf{s}_i$, the
points closer to $\mathbf{s}_i$ than to any other generator, clipped to the outline $\Omega$.
The generator is the cell center. The engine puts one generator on each vertex of a river
line, so the river runs through a chain of centers. It puts a pair of mirror generators across
each segment of a contact, a shore, a barrier or the catchment boundary, after
{cite:t}`berge2019voronoi`, so the segment is a face. Other generators sit on the domain
boundary. Free generators fill the rest with the density $\ell^{-2}$, and a Lloyd relaxation
weighted by $\ell^{-4}$ moves them. So the engine draws about $\int_\Omega \ell^{-2}\,\mathrm{d}A$
generators, one per cell of area $\ell^2$ ({ref}`mesh-budget`).

So each cell lies in one zone, and the cells of a lake are those inside its shore. Where a
river crosses a contact, the contact yields on a short segment, and the river cell there takes
the minimum of its pixels as top ({ref}`mesh-top`). A flow barrier never yields, and the river
chain crosses it through a barrier face. Every face is the perpendicular bisector of two
generators, so $\varphi_{nm} = 0$ where both cells kept their generator as center. As a check,
36 generators on a $6 \times 6$ lattice, the 16 inner ones moved at random, give 36 cells at
$0^\circ$ on every connection.

(mesh-angle)=
## 5. Flow between two cells, and the angle

MODFLOW 6 writes the flow between two cells as $G_{nm}\,(h_m - h_n)$, the two-point term of
{eq}`eq-cell-balance` {cite:p}`harbaugh2005,langevin2017`. It is exact only when the
conductivity is isotropic in the plane and the line between the centers is perpendicular to
the shared face. The code measures the departure as an angle. With $\mathbf{d}_{nm}$ the vector
between the centers and $\mathbf{n}_{nm}$ the unit normal of the shared edge, it reads

$$
\varphi_{nm} = \arccos\!\left(\frac{\lvert \mathbf{d}_{nm} \cdot \mathbf{n}_{nm} \rvert}
{\lVert \mathbf{d}_{nm} \rVert}\right).
$$ (eq-nonorthogonality)

Over the edges shared by two cells, the code keeps the median, the 95th and 99th percentiles,
the maximum and the share of angles above {toml}`mesh.quality.skewed_angle`, 30 degrees. The effect on the flux and the XT3D
trigger are on {doc}`solvers/xt3d-on-irregular-disv-meshes`. For example, the two triangles of
a $2 \times 1$ rectangle cut along its diagonal have their centers at $(2/3, 1/3)$ and
$(4/3, 2/3)$, so $\cos\varphi = 4/5$ and $\varphi \approx 36.9^\circ$. The four corners of the
same rectangle, taken as seeds, give four Voronoi cells of $1 \times 0.5$, all at $0^\circ$.

```{eval-rst}
.. plot:: theory/figures/mesh_voronoi.py
   :alt: Two triangles and their angle, and 36 seeds with their Voronoi cells.
   :caption: Left: the two triangles above. Right: the 36 seeds of the check of
      :ref:`mesh-voronoi`, their 50 triangles (dotted) and their Voronoi cells (blue).
```

The two-point term also assumes that the line of the centers crosses the face in its middle.
On a face of length $L$ crossed at a distance $s$ from one end, the bisection offset is

$$
\beta = \frac{\lvert s - L/2 \rvert}{L},
$$ (eq-bisection-offset)

which is 0 for a bisected face and 0.5 when the line passes through a face end. A cell takes
the largest $\beta$ of its faces. A Voronoi face is bisected only when its two generators sit
at the same distance from its two ends, so the offset can be large where the angle is zero.

```{eval-rst}
.. plot:: theory/figures/mesh_face_offset.py
   :alt: The bisection offset of two Voronoi cells and of two triangles.
   :caption: Left: two Voronoi cells whose generators sit 0.6 above the middle of their face
      (square). Right: the two triangles above. Both measures are those of the quality report.
```

(mesh-top)=
## 6. The top of a cell

The top of a cell is one number read from the DEM $Z$. By default it is the value at the
center. {toml}`model.top.statistic` asks for a statistic of the pixels of the cell instead. The
bottom always takes the value at the center.

### Centroid

The code interpolates the DEM at the cell center between the four pixel centers around it,
with a zero weight on a nodata pixel:

$$
\tilde z_c = \frac{\sum_{k=1}^{4} w_k\, Z_k\, \mathbf{1}[Z_k \text{ valid}]}
{\sum_{k=1}^{4} w_k\, \mathbf{1}[Z_k \text{ valid}]} .
$$

The cell is inactive when its center is outside the raster or the four pixels are nodata. On
an incised channel the center often falls on a bank, so the cell is too high. On a `voronoi`
mesh, a river cell whose center lies off the river line takes the minimum of its pixels in this
mode too. This happens where a contact crosses the river, where two thalwegs share a cell and
at a river end near the boundary.

### Zonal

The zonal rule reduces the pixels whose center falls in the cell. A pixel is a channel pixel
when the stream network drawn from the DEM marks it, with the mask widened by
{toml}`model.top.channel_buffer` pixels. With {toml}`model.top.channel` at `none`, every pixel
is a hillslope pixel. With the statistic of {toml}`model.top.channel` on the channel pixels and
of {toml}`model.top.statistic` on the others, the top reads

$$
z_{\mathrm{top},c} =
\begin{cases}
\operatorname{stat}_{\mathrm{ch}}\{Z_p : p \in P_c^{\mathrm{ch}}\}
  & P_c^{\mathrm{ch}} \neq \emptyset, \\[0.5ex]
\operatorname{stat}_{\mathrm{hill}}\{Z_p : p \in P_c\}
  & P_c^{\mathrm{ch}} = \emptyset \text{ and } \lvert P_c \rvert \ge n_{\min}, \\[0.5ex]
\tilde z_c & \text{otherwise,}
\end{cases}
$$ (eq-zonal-top)

with $n_{\min}$ = {toml}`model.top.min_pixels`. Then a hillslope top more than $\varepsilon_z$ =
{toml}`model.top.spike_guard` away from $\tilde z_c$ goes back to it, which guards against a
nodata edge. Channel cells are exempt, and $\varepsilon_z = 0$ switches the guard off. A
lowered top must also stay above the bottom. On the regular grid the code raises the top to at
least $z_{\mathrm{bot},c} + b_{\min}$, with $b_{\min}$ = {toml}`model.top.min_thickness`. On a
triangle or Voronoi mesh the top stays. The bottom follows it down when the column left is
thinner than $b_{\min}$ or than a tenth of the column of the center sample:

$$
z_{\mathrm{bot},c} \leftarrow z_{\mathrm{top},c}
- \max\bigl(\tilde z_c - z_{\mathrm{bot},c},\ b_{\min}\bigr).
$$

The cell then keeps the thickness of its center sample, because MODFLOW 6 cannot solve under
Newton a column of a few decimeters next to neighbors of tens of meters. Elsewhere the bottom
stays, so a lowered top thins every layer of the column.

```{eval-rst}
.. plot:: theory/figures/mesh_zonal_top.py
   :alt: A cell over an incised channel and its three candidate tops.
   :caption: A cell of 32 m radius over 5 m pixels, its center on a bank 18 m from a channel
      incised 2 m (blue). The center sample and the hillslope median sit about 4 m above
      the channel minimum of the zonal rule.
```

On a structured grid whose cells cover fewer than two DEM pixels, the resampled top is kept and
a warning says so. A site with no stream network drawn from the DEM has no channel pixel, and a
warning says so too.

(mesh-layers)=
## 7. Thickness and layers

One table, {toml}`model.layers`, cuts each column into layers for MODFLOW 6 and MODFLOW-NWT
alike. With `n`, `growth` or `shares`, the layers are the same shares of the thickness in every
cell ({eq}`eq-layer-bottom`, {ref}`gwf-layers`). Every layer shares the cells of the plan. A
cell is inactive in every layer when its top or its bottom is nodata, not finite, or at or
below the nodata value.

(mesh-layer-surfaces)=
### Layers by surfaces

With {toml}`surfaces|model.layers.surfaces`, each entry gives the base of its layer with one
key: a `thickness` below the layer above (below the terrain for the first layer), a `depth`
below the terrain, an `altitude`, or a `map` of {toml}`data.maps`. The last layer has no base
and ends on the bottom of the aquifer ({ref}`gwf-domain`). A raster that leaves a cell without
a value is refused. Each base stays between the bottom of the aquifer and the base of the layer
above, so bases never cross. Where a layer is thinner than its
{toml}`min_thickness|model.layers.surfaces`, the code pinches it out as
{toml}`model.layers.pinch_out` says:

| `pinch_out` | What the cell becomes |
|---|---|
| `pass_through` | a vertical pass-through cell, `idomain = -1`. Its thickness goes to the active cell below it, or above it at the base of the column, so the column keeps its top, its base and its transmissivity |
| `keep_min_thickness` | a cell of the minimum thickness. Its base moves down, and so do the bases of the layers below it and the base of the aquifer |

```{eval-rst}
.. plot:: theory/figures/mesh_pinch_out.py
   :alt: Three layers by surfaces with the two pinch-out rules.
   :caption: The base of the middle layer comes from a raster (dotted) that rises to the layer
      above, with a ``min_thickness`` of 4 m. Left: the thin cells pass their thickness to the
      layer below. Right: they keep 4 m and the base below them moves down.
```

With `pass_through`, a column whose layers are all too thin keeps its thickest layer active.
`idomain` is 1 for an active cell, 0 for an inactive one and -1 for a pass-through cell.
MODFLOW 6 connects the cells above and below a pass-through cell. A lake over such a column
reads the active cells under it ({ref}`lakes-connections`). MODFLOW-NWT has no such cell, so
it refuses `pass_through`. The build refuses an active cell whose top is at or below its bottom.

```toml
[model.layers]
surfaces = [
  { name = "weathered", thickness = 15.0 },
  { name = "fresh" },
]
```

(mesh-top-active)=
### The top active layer

With pass-through cells, the first layer is not always the top of the column. The model reads
the top active layer of each column. A well or an observation without a layer goes to that
cell. The drains, the imposed heads, the evapotranspiration surface and the computational top
read the same cell ({doc}`solvers`).

(mesh-budget)=
## Three sizes, read in order

Three keys speak of a size, and each one reads the one before it.

1. The `resolution` of an entry of {toml}`data.dem.sources` asks a provider for a pixel. With a
   DEM file, the file has its own pixel.
2. {toml}`site.resolution` aggregates that pixel before anything is delineated. The routing
   surface, the catchment, the mesh and the model top take the result. Unset, the pixel stays.
3. {toml}`mesh.cell_size` sizes the cells of the model. Unset, it is the pixel from step 2. A
   triangle or a Voronoi mesh never grades finer than this pixel, whatever a size says.

So the same run can route on 25 m, and solve on 50 m cells. A cell size changes the cells, and
never the surface that was delineated.

## 8. How many cells a size costs

The cost of a run grows with the number of cells, so this section counts them. For the three
engines, {toml}`mesh.cell_size` is the side $\ell$ of the square that has the mean area of a
cell. Over an area $A_\Omega$, a mesh then holds about $A_\Omega/\ell^2$ cells. The grid of
pixel side $\Delta$ is the case $N_S = A_\Omega/\Delta^2$. With a size field,
$A_\Omega/\ell^2$ becomes $\int_\Omega \ell(\mathbf{x})^{-2}\,\mathrm{d}A$.

The same count does not give the same edge. An equilateral triangle of side $\ell_T$ has the
area $\frac{\sqrt3}{4}\ell_T^2$, and a Voronoi hexagon has $\frac{\sqrt3}{2}\ell_V^2$ when
neighboring seeds are $\ell_V$ apart, so

$$
N_T = \frac{4}{\sqrt3}\,\frac{A_\Omega}{\ell_T^2} \approx 2.31\,\frac{A_\Omega}{\ell_T^2},
\qquad
N_V = \frac{2}{\sqrt3}\,\frac{A_\Omega}{\ell_V^2} \approx 1.15\,\frac{A_\Omega}{\ell_V^2}.
$$ (eq-cell-count)

Setting $N_T = N_V = A_\Omega/\ell^2$ gives $\ell_T = \sqrt{4/\sqrt3}\,\ell \approx 1.52\,\ell$ and
$\ell_V = \sqrt{2/\sqrt3}\,\ell \approx 1.07\,\ell$. So at the cell count of a grid of pixel
$\Delta$, the Voronoi generators are $1.07\,\Delta$ apart and the triangles have a side of
$1.52\,\Delta$.

The count of a real run differs: lines and size field add cells, and $N_S$ counts the whole
raster box, while a mesh lies in $\Omega$.

```{eval-rst}
.. plot:: theory/figures/mesh_cell_count.py
   :alt: Number of cells against the pixel side, the seed distance and the triangle side.
   :caption: :eq:`eq-cell-count` for :math:`A_\Omega` = 120 km². Each dot holds 21406 cells. The
      Voronoi dot sits at 1.07 times the pixel side and the triangle dot at 1.52 times.
```

(mesh-acceptance)=
## 9. The checks the code applies

The code refuses a mesh when its inputs are wrong. Apart from the `voronoi` build, it refuses
no mesh for its shape, it warns. The table lists the checks that the sections above do not give.

| What is checked | Rule | What happens |
|---|---|---|
| Solver and mesh | the solver reads the engine of `[mesh]` | refused when the file is read |
| Refinement tables | {toml}`mesh.rivers`, {toml}`mesh.lakes`, {toml}`mesh.wells` and `[[mesh.zones]]` require a generated `triangle` or `voronoi` mesh | refused when the file is read |
| River size | {toml}`mesh.rivers.cell_size` and each size of {toml}`mesh.rivers.by_order` at most {toml}`mesh.cell_size` | refused |
| Voronoi build | each cell covers its generator, the faces lie on their lines, river chains are connected, the areas add up to the domain | the build stops |
| Top and bottom | one valid cell at least, and the bottom strictly below the top on every valid cell | refused with E101 |
| Cell shape | no triangle corner under 20 degrees, no concave cell, and on a mesh that is not orthogonal no face crossed more than 0.25 of its length from its middle | warning at build |
| Imported triangulation | no vertex inside an edge that does not hold it | a T-junction is refused with its coordinates, duplicate vertices warn |
| Wells | a well given by coordinates lies in the mesh | refused with E101 |

A script can inspect the geometry of any grid on demand from `run.grid()`. Calling
`quality(grid)` returns a `MeshQA` summary with the quantiles of cell area, size, neighbor
ratio, center offset, non-orthogonality, bisection offset and corner angles, and the counts of
sharp triangles and concave cells. Calling `cell_quality(grid)` returns the eight per-cell
arrays `cell_area`, `neighbour_ratio`, `center_offset`, `nonorthogonality`,
`bisection_offset`, `min_angle`, `max_angle` and `concavity` (how far the largest corner
exceeds 180 degrees, zero on convex cells).

```python
from hydromodpy.mesh.quality import cell_quality, quality

grid = run.grid()
report = quality(grid)
fields = cell_quality(grid)
```

(mesh-catchment-fraction)=
## 10. The catchment of a cell

The delineated catchment is a polygon, and its outline can cross a cell. When the basin of the
run is its catchment, the model stores for each cell the share of its area that lies inside the
polygon, from 0 to 1, as the field `catchment_fraction`. The share is exact, because the code
intersects the polygon with the cells that the outline cuts. An export of a quantity over the
catchment weighs the cells with these shares ({doc}`downslope-distance`). The basin of the
descent D, the cells whose descent passes through the outlet, does not change
({ref}`streams-route-drainage`). It stays all or nothing, and it still gives the `catchment`
line of the budget and the discharge at the outlet, which are hydraulic quantities. The two can
differ by the few cells on the outline where the basin of D and the polygon disagree.

A synthetic domain has no catchment polygon and stores no share of one. Its basin of D is the
largest basin of the domain.

## Assumptions

- A cell has one top and one bottom, so the surface inside the cell is flat.
- A mesh is fixed for the run. It does not move with the water table.
- The conductivity is isotropic in the plane unless the flow sets `K22` or the angles of the
  tensor, which MODFLOW 6 alone reads ({ref}`gwf-tensor`).
- The coordinates are in a projected CRS in meters. The size field, the 1 mm merge of the
  Voronoi vertices and every distance of the engines rely on it.
- The zonal rule takes the channel pixels from the stream raster of the delineation. It does
  not read the observed network.

(mesh-limits)=
## Limits

- Boussinesq cannot run on Voronoi cells, nor MODFLOW-NWT on a refined mesh.
- Gmsh does not give the same triangulation to the bit across builds. Keep the mesh file and
  read it with {toml}`mesh.path` to repeat a run on the same cells.
- One request and one {toml}`mesh.seed` give one Voronoi mesh on one machine, GEOS and scipy
  build. Another build can give the same quality with another connectivity.
- Where the size field grows at its largest slope, a Voronoi center sits off its cell
  centroid by about a quarter of the slope times the cell size.
- A lake arm narrower than the local cell cannot hold a pair of generators. The faces then
  follow part of the shore, and the cells of the lake are those its polygon overlaps.
- A head imposed on a side applies at the centers of the cells with a face on it: half a cell
  from the side on a regular grid, a third of the height on triangles, on the side for Voronoi
  cells.
- The tenth of the column that moves a bottom under a lowered top is empirical. It keeps the
  cells next to a quarry solvable.
- The layers are an extrusion of the plan, so the footprint and the size of the cells never
  change with depth.
- Two face lines that meet at less than 53 degrees make a gap that closes at the corner, so the
  cells at its tip take the size of the DEM pixel. Lines closer than a tenth of a pixel count
  as one.
- A nodata value read as an elevation gives a cell kilometers deep with a clean top, and the
  run converges. Check the thickness of the mesh.
- Under Newton, XT3D can fail to converge on triangle cells, and the run stops with E401. The
  cause and the two ways out are on {doc}`solvers/xt3d-on-irregular-disv-meshes`.
- A refinement zone that reads an earlier run needs that run in the project.

## See also

- {doc}`solvers`: what the solvers do with the cells.
- {doc}`solvers/xt3d-on-irregular-disv-meshes`: the XT3D terms and their trigger.
- {doc}`groundwater-flow`: the equation the cells discretize.
- {doc}`../contribute/architecture`: where the planner and the engines are in the code.

