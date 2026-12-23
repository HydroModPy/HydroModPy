# XT3D on irregular meshes

The two-point flux of {eq}`eq-cell-balance` is exact when the line between two cell centers is
perpendicular to the shared face and the conductivity is the same in every horizontal
direction. On irregular cells it is not. XT3D {cite:p}`provost2017` is the correction MODFLOW 6
offers, and this page gives the rule that turns it on. The angle of a connection is defined on
{ref}`mesh-angle`.

::::{dropdown} Notation of this page
```{hmp-notation}
darcy cell conductance connection normal tangent nonortho
```
::::

(xt3d-error)=
## The error of the two-point flux

For an isotropic conductivity, the flux through the face shared by cells $n$ and $m$ is
$\mathbf{n}_{nm}\cdot\mathbf{q} = -K\,\mathbf{n}_{nm}\cdot\nabla h$. Write the unit vector of
the connection, $\hat{\mathbf d}_{nm} = \mathbf{d}_{nm} / \lVert\mathbf{d}_{nm}\rVert$, as
$\cos\varphi_{nm}\,\mathbf{n}_{nm} + \sin\varphi_{nm}\,\mathbf{t}_{nm}$, where $\mathbf{t}_{nm}$
is the unit vector along the face. Then

$$
\mathbf{n}_{nm}\cdot\nabla h
= \frac{\hat{\mathbf d}_{nm}\cdot\nabla h}{\cos\varphi_{nm}}
- \tan\varphi_{nm}\;\mathbf{t}_{nm}\cdot\nabla h .
$$ (eq-xt3d-split)

The heads $h_n$ and $h_m$ give the first term only. The conductance $G_{nm}$ keeps it and drops
the second, the head gradient along the face times $\tan\varphi_{nm}$. This share is zero on an
orthogonal connection, 0.27 of the tangential gradient at 15 degrees, 0.58 at 30 degrees and 1
at 45 degrees. A conductivity with two different horizontal values adds a similar term where its
axes do not follow the connections, even on an orthogonal grid. The vertical $K_z$ follows the
layers and needs no XT3D.

(xt3d-correction)=
## What XT3D computes

XT3D writes the flux through each face with the full head gradient, estimated from the heads of
both cells and of their neighbors. The tangential term is then in the balance. The price is a
wider stencil and a matrix that is not symmetric, so HydroModPy promotes a `simple` IMS preset
to `complex` ({ref}`solvers-newton-ims`). The validation case `patch_test_skewed_triangles`
carries a uniform flow, with a head drop of 0.2 m, across a strip of skewed triangles. The head
RMSE is 0.0057 m with the two-point flux and 3 × 10⁻⁸ m with XT3D.

```{eval-rst}
.. plot:: theory/figures/xt3d_error.py
   :alt: The dropped share tan phi against the connection angle, and the accepted head errors with and without XT3D.
   :caption: Left: the share :math:`\tan\varphi_{nm}` of :eq:`eq-xt3d-split`, with the 30°
      angle of the rule below. Right: the largest errors the patch test accepts with each flux.
```

(xt3d-rule)=
## When HydroModPy turns it on

The code decides once per run and takes the first row of this table that fits. The rule is in
`hydromodpy/solvers/modflow6/packages.py`, and its angle and its share are the keys of
`[solver.full_gradient]`.

| Case | XT3D | Why |
|---|---|---|
| {toml}`solver.xt3d` is written | as written | your value wins. `false` against a tensor row below raises a warning |
| `angle2` or `angle3` not zero on a cell | on | MODFLOW 6 reads these angles only under XT3D |
| `K22` different from $K$ on a cell whose `angle1` is not a multiple of 90 degrees, or on any cell of an unstructured mesh | on | the axes of the tensor leave the connections |
| Regular grid | off | the connections are orthogonal and follow the axes |
| Triangle cells | on | the flux between the vertex means of two triangles is not consistent, whatever the angle |
| More than 5 % of the connections, or the 95th percentile of $\varphi_{nm}$, above 30 degrees | on | the dropped term reaches 0.58 of the tangential gradient |
| Otherwise | off | the dropped term is small |

The two tensor rows come first ({ref}`gwf-tensor`), because their error does not shrink with
refinement. XT3D costs run time, more on a model with many layers. The code turns it on without
a message, so read the mesh and the tensor you wrote when a run is slow.

The Voronoi cells of the `voronoi` engine are orthogonal by construction ({ref}`mesh-voronoi`),
so XT3D stays off there when `K22` equals $K$.

## Assumptions

- The conductivity is isotropic in the horizontal plane unless the flow sets `K22` or the
  angles.
- The code measures the angle of a connection in the plan. The layers are an extrusion, so the
  vertical connections are orthogonal.

## Limits

- XT3D exists in MODFLOW 6 only. MODFLOW-NWT runs on regular grids, and the Boussinesq solver
  has no correction for skewed cells.
- Any `K22` on an unstructured mesh turns XT3D on, even if the connections happen to follow the
  axes of the tensor.
- On triangle cells under Newton, XT3D can cycle without converging, and the run stops with
  E401. MODFLOW 6 scales the XT3D face area by the saturation of the upstream cell, but the cross
  term of XT3D is not zero at equal heads. The `voronoi` engine needs no XT3D. With
  `xt3d = false` a triangle run converges, but its heads carry the error of the two-point flux.

## See also

- {doc}`../mesh`: the mesh engines, the Voronoi cells and the angle of a connection.
- {doc}`.`: the packages MODFLOW 6 writes.
