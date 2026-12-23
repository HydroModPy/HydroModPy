Boussinesq theory
=================

This page gives the equations of the in-house Boussinesq solver, in the order the
code applies them, with what they assume and where they stop being true. It does not
say how to set up a run: the solvers and what each supports are in :doc:`../reference/solvers`.

The solver is not a MODFLOW wrapper. It writes one mass balance per triangular cell
of a 2D mesh, with the hydraulic head as the unknown. The equation behind it is the
Boussinesq equation under the Dupuit assumptions
:cite:p:`boussinesq1877,boussinesq1904,dupuit1863`; a textbook treatment is
:cite:p:`brutsaert2005`.

.. note::

   **Scope.** The solver is chosen with :toml:`solver.name` = ``boussinesq``. It runs one layer
   on a triangular mesh (:toml:`mesh.engine` = ``triangle``). It reads the conductivity and the
   specific yield, and nothing else about the material. It builds recharge, wells, imposed heads
   and a drain at the ground. A file that asks for another term of ``[model]`` is refused (see
   `Limits`_).

Notation
--------

Every quantity is per cell :math:`i`, or per edge :math:`e` between two cells, unless
the table says otherwise. Lengths are in meters, times in seconds, rates in m/s.
Every symbol of the site is on :doc:`notation`.

.. dropdown:: Notation of this page

   .. hmp-notation::

The residual of a cell is in m\ :sup:`3`/s. The recharge and the two surface rates
are in m/s, so they enter the balance multiplied by the area :math:`a_i`.

From the Boussinesq equation to one residual per cell
-----------------------------------------------------

The solver does not discretize the differential form of the equation. It integrates the balance
over each triangle and writes the flux through each edge with a two-point formula between the
centroids. This is a cell-centered finite-volume scheme with one head per cell. The code is
``hydromodpy/solvers/boussinesq/``, from ``flow.py`` to ``balance.py`` and ``petsc.py``.

The sign convention is the one of the code. A residual term that is positive removes
water from the cell. Recharge and injection therefore enter with a minus sign. A
converged solution satisfies :math:`R_i \approx 0` in every cell that is not
constrained.

1. Saturated thickness and transmissivity
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The nonlinear solver may try a head below the bottom of the aquifer or above the land surface.
The flux reads it through a thickness that is always admissible:

.. math::

   B_i(h) = \min\bigl(\max(h_i - z_{\mathrm{bot},i},\ 0),\ H_i\bigr),
   \qquad
   T_i(h) = K_i\,B_i(h)

The thickness is zero for a head at or below the bottom, and :math:`H_i` for a head at or above
the land surface. A head above the land surface does not add transmissivity. The top and the
bottom of a cell are read at its centroid.

2. Flow between two cells
~~~~~~~~~~~~~~~~~~~~~~~~~

Take an internal edge :math:`e` shared by cells :math:`a` and :math:`b`. The solver writes one
oriented flux, positive when water leaves :math:`a` and enters :math:`b`:

.. math::
   :label: eq-bq-edge-flux

   q_e = -\tau_e\,(h_b - h_a),
   \qquad
   \tau_e = K^{H}_e\,\bar{B}_e\,\frac{L_e}{d_e}

where :math:`K^{H}_e = 2 / (1/K_a + 1/K_b)` is the harmonic mean of the two
conductivities, and zero if either is not positive. :math:`\bar{B}_e =
(B_a + B_b)/2` is the mean of the two saturated thicknesses. The flux enters the two cells with
opposite signs, so water is conserved across every edge.

The thickness of the edge is the arithmetic mean, not the thickness of the donor
cell. The flux therefore does not fall to zero when the cell that gives water is
dry. On a sloping substratum a dry cell can sit higher than its wet neighbor and
be asked to give water it does not hold. That is the case the lower obstacle
handles (see `The lower obstacle`_).

.. plot:: theory/figures/bq_stencil.py
   :alt: Two triangles with their centroids and shared edge, and the flow between them against the saturated thickness of the upper one.
   :caption: Left: the two cells of :eq:`eq-bq-edge-flux`, the shared edge of length
      :math:`L_e` and the distance :math:`d_e` between the centroids. Right: cell
      :math:`b` sits 6 m higher on the substratum and drains into :math:`a`, whose
      saturated thickness stays 5 m.
      Look at :math:`B_b = 0`: with the mean thickness the dry cell :math:`b` still gives
      water, where a donor thickness would give none.

3. Cells with an imposed head
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The solver imposes a head on cells, not on edges. A :toml:`model.boundaries` table gives the
head, and it holds on:

- a side of the mesh (``west``, ``east``, ``north``, ``south``): the cells with an edge on that
  side;
- the ocean (``ocean``): every cell of the model whose land surface is at or below the highest
  sea level of the run;
- a named boundary with :toml:`cells|model.boundaries.<name>.cells`: the cells of that group
  of the mesh.

Where two boundaries claim a cell, one head wins, the ocean first, then a named boundary, then a
side. An outer edge that carries no boundary is a no-flow edge.

On a constrained cell the head is overwritten by :math:`H^D_j` before any flux is computed, and
the row of the nonlinear system is replaced by the constraint itself:

.. math::

   h_j = H^D_j,
   \qquad
   \text{solver row of } j:\ h_j - H^D_j = 0,
   \qquad
   \Phi^D_j = -R_j

:math:`R_j` is the balance the cell would have had if it were free. The constraint carries
:math:`\Phi^D_j = -R_j`, which is positive when water leaves the model through that cell. A
constrained cell is a boundary, as in MODFLOW: its recharge, wells and drain do not act, it
stores nothing in the budget, and its flux is the water its free neighbors send in or draw out.

Because the head is pinned at the centroid of the cell and not on the edge, the solution at the
boundary cell differs from the value on the edge by about the gradient times half a cell.

4. Recharge and wells
~~~~~~~~~~~~~~~~~~~~~

The recharge :math:`N_i` is a rate per unit of area, constant over a stress period, one value
per cell. The volume rate that enters the cell is :math:`a_i N_i`. A steady period takes the
rate :toml:`model.recharge.steady_rate` gives, the mean of the run unless told
(:doc:`forcing`). This solver has no evapotranspiration.

A well is a volume rate :math:`\Phi^{\mathrm{well}}_i`, positive for injection and negative for
pumping. It sits on the triangle that holds it, in the one layer of the model. A well in another
layer is refused. Wells that fall in the same triangle add up.

5. The top drain
~~~~~~~~~~~~~~~~

The drain removes water only where the head is above the land surface:

.. math::

   q^{\mathrm{drain}}_i = C_i\,\max\bigl(h_i - z_{\mathrm{top},i},\ 0\bigr)

It is an outflow, and enters the residual with a plus sign. The conductance :math:`C_i` is
:toml:`model.drain.conductance` when it is written and positive. Otherwise the code derives
:math:`C_i = K_i\,a_i/b`, with :math:`b` the drain bed thickness
:toml:`model.drain.bed_thickness`, 1 m by default. It is the derivation of both MODFLOW solvers
(:doc:`exits/drains-and-et`), without their floor for a degenerate cell.

The drain is never off. A run with no :toml:`model.drain`, and a cell that holds no drain row,
still drains through :math:`K_i a_i/b` when its head rises above the land surface.

The discharge that a calibration reads from this solver is the sum over the cells of this drain
flow and of the release at the surface defined below.

6. Storage and the time step
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A transient run adds a storage term, with a backward Euler time scheme. The volume
held by a cell is bounded below and not capped:

.. math::
   :label: eq-bq-storage

   M_i(h) = a_i\,S_{y,i}\,\max\bigl(h_i - z_{\mathrm{bot},i},\ 0\bigr)

and the term that enters the residual is

.. math::

   \frac{M_i(h^{\mathrm{new}}) - M_i(h^{\mathrm{old}})}{\Delta t}

Transmissivity uses the capped thickness :math:`B_i`; storage does not. Two reasons
explain the difference. A head below the bottom must not give a negative volume.
A head above the land surface, which the head-only closures allow, must keep the
memory of the previous step: with a capped volume, the change of storage over the
step would be lost.

Each transient period is split into :toml:`run.substeps` backward Euler steps of equal length
:math:`\Delta t`, one by default. A time step multiplier other than 1 is refused. The forcing is
constant over the period. A steady period is solved on its own, with no storage term.

A stamp closes its period (:doc:`time-alignment`). A period exports the heads at its end, those
of its last step, and the mean of the fluxes of its steps: recharge, wells, drain, release at
the surface and imposed heads. The internal steps of the PETSc obstacle engines (VI sub-steps,
TS steps) are averaged the same way. The change of storage over the period, recomputed from the
heads at both ends, then closes the budget with these means.

7. The residual of a free cell
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

For every free cell, the transient problem is the sum of the storage term, the
internal fluxes, the drain, the release at the surface :math:`s_i` (defined below), the
recharge and the wells, all at the new time level:

.. math::
   :label: eq-bq-transient-residual

   R_i^{\mathrm{transient}}(h^{\mathrm{new}})
   = \frac{M_i(h^{\mathrm{new}}) - M_i(h^{\mathrm{old}})}{\Delta t}
   + R^{\mathrm{int}}_i(h^{\mathrm{new}})
   + q^{\mathrm{drain}}_i(h^{\mathrm{new}})
   + a_i\,s_i(h^{\mathrm{new}})
   - a_i\,N_i
   - \Phi^{\mathrm{well}}_i
   = 0

:math:`R^{\mathrm{int}}_i` is the sum of the edge fluxes of the cell. The steady
problem is the same residual without the storage term. The mixed closure takes
:math:`s_i` as an unknown instead of computing it.

What happens at the surface and at the bottom
---------------------------------------------

A cell can be full to the land surface, or empty down to the bottom. The head-only
residual above needs a rule for the water that cannot be stored. The solver offers three
families of rules, chosen by :toml:`solver.surface`. With ``auto``, every engine except
``petsc`` uses the first, and ``petsc`` uses the complementarity closure.

The regularized partition
~~~~~~~~~~~~~~~~~~~~~~~~~

The ``regularized_partition`` closure keeps the head as the only unknown. It
releases water at the surface by a smooth function of the depth of the water table,
so that there is no sharp on and off at the moment the cell is full.
The depth of the water table below the land surface is

.. math::

   d_i(h) = H_i - B_i(h),

zero for a head at or above the top and the whole thickness for a dry cell. The sum
of the fluxes through the edges of the cell is :math:`R^{\mathrm{int}}_i` (step 2).
The water that arrives at the cell, per unit of area and besides its storage, is the
lateral inflow, the recharge and the wells, each with its sign, a pumping well being
negative:

.. math::

   \gamma_i = \max\!\left(-\frac{R^{\mathrm{int}}_i}{a_i} + N_i
   + \frac{\Phi^{\mathrm{well}}_i}{a_i},\ 0\right)

and the release is

.. math::
   :label: eq-bq-partition

   s_i(h) = \exp\!\left(-\frac{d_i(h)}{\delta}\right)\gamma_i

The depth scale :math:`\delta` is :toml:`solver.release_depth`, 0.05 m by default. A cell with an imposed head releases nothing: its constant-head flux
carries the water it receives. The law follows the regularized partition of seepage
and subsurface flow of :cite:t:`marcais2017`, smoothed over the depth of the water
table in meters. The factor in front of :math:`\gamma_i`:

.. plot:: theory/figures/bq_partition.py
   :alt: The release factor against the depth of the water table below the land surface, on a linear and a log scale, for three depth scales.
   :caption: The factor of :eq:`eq-bq-partition`. The dots are the depths 0,
      0.05, 0.1, 0.2 and 1 m. Look at the left panel: with the default 0.05 m the
      factor is 0.37 one depth scale below the surface and 0.018 at 0.2 m. The right
      panel shows that at 1 m it is 2e-9, whatever the thickness of the aquifer. The
      dotted and dash-dotted curves are the depth scales 0.02 and 0.1 m.

A cell full to the surface releases the whole of what arrives, a water table 5 cm
under the surface about a third of it, and a water table 1 m under the surface
nothing that matters. As :math:`\delta` goes to zero the law becomes the threshold of
the complementarity closure below. A smaller :math:`\delta` comes closer to that
threshold and makes the Newton solve stiffer: near the surface, the release switches
on and off with the sign of the arriving water. So the line search of the sparse
engine asks the L2 norm of the residual to fall, which a Newton step lowers, and not
its largest entry, which one cell on that kink can hold. Convergence still reads the
largest entry. If Newton still stops, an engine other than PETSc solves again from a depth scale 16 times larger and
halves it down to the one asked, each solve starting from the heads of the last. Only
the solve at the depth asked can be the answer, so a run that converges directly does
not change. This is a pragmatic law and not a model of overland flow. The four engines use the
same law.

The complementarity closure
~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``complementarity`` closure turns the surface into an exact threshold. It adds
one unknown per cell, the saturation excess :math:`q^{\mathrm{ex}}_i`, and replaces
:math:`s_i` by it. The head cannot rise above the land surface, and water is
released only when the head is at the surface:

.. math::

   0 \leq q^{\mathrm{ex}}_i \;\perp\; z_{\mathrm{top},i} - h_i \geq 0

that is, both quantities are non-negative and their product is zero. If the head is
below the surface, nothing is released. If something is released, the head is at the
surface. The release is solved together with the heads, so the balance and the
threshold hold at the same time.

The code does not solve the inequalities. It turns each pair into one equation with
the Fischer-Burmeister function :math:`\phi_\mathrm{FB}(u, v) = \sqrt{u^2 + v^2} - u - v`,
which is zero exactly when :math:`u \geq 0`, :math:`v \geq 0` and :math:`u v = 0`. The
rate is scaled by a rate :math:`q_s` and the gap by a length :math:`h_s`, so that
both arguments are of order one:

.. math::

   \phi_\mathrm{FB}\!\left(\frac{q^{\mathrm{ex}}_i}{q_s},\ \frac{z_{\mathrm{top},i} - h_i}{h_s}\right) = 0

The length :math:`h_s` is the thickest cell of the mesh, and at least 1 m. The rate
:math:`q_s` is the largest of the recharge, the well rate per unit of area, the
conductivity, and in a transient run :math:`S_y h_s / \Delta t`, with a floor of
:math:`10^{-12}` m/s. These scales are numerical. They change the conditioning of
the system and not its solution. A constrained cell does not release: its unknown
:math:`q^{\mathrm{ex}}` is held at zero.

.. _bq-lower-obstacle:

The lower obstacle
~~~~~~~~~~~~~~~~~~

The head must also stay at or above the bottom of the aquifer:

.. math::

   z_{\mathrm{bot},i} \leq h_i \leq z_{\mathrm{top},i}

The mixed closure enforces the lower bound with a second unknown per cell,
:math:`q^{\mathrm{dry}}_i`, and a second complementarity:

.. math::

   0 \leq q^{\mathrm{dry}}_i \;\perp\; h_i - z_{\mathrm{bot},i} \geq 0

with the same Fischer-Burmeister form in the scaled variables. The three unknowns
per cell are :math:`(h_i, q^{\mathrm{ex}}_i, q^{\mathrm{dry}}_i)`: the system has
three times as many unknowns as there are cells.

:math:`q^{\mathrm{dry}}_i` is not a leak through the substratum. It is a numerical
unmet demand. When a cell is empty, its balance may ask to remove more water than
the aquifer holds. :math:`q^{\mathrm{dry}}_i` cancels that excess so that the
storage cannot go below zero. It enters the balance of the cell with the sign
opposite to a removal:

.. math::

   R_i \leftarrow R_i - a_i\,q^{\mathrm{dry}}_i

If a cell sits at :math:`h_i = z_{\mathrm{bot},i}`, the term offsets the remaining
demand and does not add water through a physical boundary. The run stores it as the
budget term ``budget_dry_deficit`` and warns. ``budget_well`` holds the pumping that was
asked, so the sum of the two is the water really pumped, and the balance closes on it.

The head-only closures have no explicit lower constraint: their storage is
lower-bounded, and the run reports whether the accepted heads went below the bottom.

One cell, by hand
~~~~~~~~~~~~~~~~~

The test ``test_single_cell_pumping_activates_lower_obstacle_exactly`` in
``tests/unit/test_boussinesq_petsc.py`` runs one
isolated cell. Its area is 1 m\ :sup:`2`, the bottom is at 0 m, the top at 2 m,
:math:`S_y = 0.2`. It starts at :math:`h = 0.1` m, with no recharge, and a well
pumps :math:`0.01` m\ :sup:`3`/s for one step of :math:`\Delta t = 10` s.

For a head above the bottom, the residual is

.. math::

   R(h) = \frac{0.2\,h - 0.2 \times 0.1}{10} + 0.01 = 0.02\,h + 0.008

It reaches zero at :math:`h = -0.4` m, which is below the bottom: no admissible head
balances the cell. At the bottom the storage term is :math:`-0.002` m\ :sup:`3`/s and
the residual is :math:`R = 0.008` m\ :sup:`3`/s. The second complementarity gives
:math:`h = 0` and :math:`a\,q^{\mathrm{dry}} = 0.008`, so

.. math::

   q^{\mathrm{dry}} = 0.008\ \text{m/s}

which is the value the test asserts. The well asked for 0.01 m\ :sup:`3`/s, the
aquifer could give 0.002 m\ :sup:`3`/s from storage, and the other 0.008 is the
unmet demand.

.. plot:: theory/figures/bq_lower_obstacle.py
   :alt: Residual of the one cell against its head, and the split of the pumped rate between storage and unmet demand.
   :caption: The cell of the test. Left: its residual against the head, from the assembly of
      the code. Without a floor on the storage (dotted), the balance reaches zero at
      :math:`h = -0.4` m (cross), below the bottom. The code's storage stops at the
      bottom, so :math:`R` stays at 0.008 there and has no root. The obstacle subtracts
      :math:`a\,q^\mathrm{dry}` (dashed) and puts the solution at :math:`h = 0` (dot).
      Right: of the 0.01 m\ :sup:`3`/s pumped, 0.002 comes from storage and 0.008 is
      unmet. :math:`q^\mathrm{dry}` is the value the test asserts, since the PETSc
      solve does not run at build time.

.. _bq-methods-engines:

Methods and engines
-------------------

:toml:`solver.surface` picks the closure and :toml:`solver.engine` the engine. A closure that
the engine does not implement is refused before the solve. The default ``auto`` engine runs the
dense ``local`` engine up to 400 cells and the sparse engine ``scipy_sparse`` above. Asked by
name, the dense engines ``local`` and ``scipy`` refuse a mesh of more than 400 cells. ``petsc``
needs ``petsc4py``, runs in serial, and is the only engine of the closures
``complementarity``, ``vi_obstacle`` and ``ts_vi_obstacle``. The two obstacle closures keep the
head between the bottom and the ground with a bounded Newton solve, one in the backward Euler
step and one inside the time integrator of PETSc. When :toml:`model.drain.conductance` is
written, they remove the upper bound, so the drain alone governs the surface.

The starting state and the time loop
------------------------------------

The run loops over the stress periods. At each period it takes the forcing of the period and
solves :toml:`run.substeps` backward Euler steps of equal length, each from the heads of the
step before, which are both the previous state and the initial guess.

When :toml:`run.first_period` is ``steady``, the default, the first period of a transient run is
solved at steady state, as in MODFLOW. The initial heads are then its first guess only. A steady
period holds one state from its start to its end, so the run reports no change of storage over
it. The TS obstacle closure steps in time only, so it solves a steady period as ``vi_obstacle``.

The initial heads come from :toml:`model.initial`: the ground, the bottom, one head, one depth,
or a ``steady`` start, which first solves one steady state under the mean forcing of the run and
starts from the result. Cyclic spin-up and a restart are not available with this solver, and the
file is refused when it asks for them.

Limits
------

- **Dupuit, one layer.** The flow is horizontal and the head is uniform over the saturated
  thickness. The solver reads one isotropic conductivity and one specific yield per cell, and no
  specific storage or anisotropy. Where this stops being true is on :doc:`groundwater-flow`. More
  than one layer, and layers by surfaces, are refused, and so are ``K22`` and the angles.
- **Skewed cells.** The two-point flux is accurate where the line between the two
  centroids is perpendicular to the edge. The solver has no correction for skewed
  cells.
- **Triangles only.** A mesh of another engine is refused.
- **Supported terms.** Recharge, wells, imposed heads on the sides, the ocean and named cells,
  and the drain. Evapotranspiration, lakes, streams, flow barriers, water transfers and the soil
  reservoir are refused, and so are the band depth, the floor, the depression option and the
  ``cells`` of the drain: the ground is an outlet on every cell here. No transport follows this solver.
- **Boundary bias.** Near a boundary with a strong gradient, the head of a pinned cell differs
  from the edge value (step 3). Refine the mesh there to reduce it.
- **Fixed steps.** A time step that does not converge ends the run with E401. The step length is
  fixed by the period and its sub-steps. The PETSc obstacle engines can refine each step further.
- **What can be read back.** The solver serves the head at a cell and the discharge over the
  domain. It has no lake stage and no routed discharge.
- **Not a model of overland flow.** The water released at the surface leaves the model. It is
  not routed downhill.

The status of the solver against the analytic cases is on :doc:`validation`. How it compares
with MODFLOW 6 and MODFLOW-NWT is on :doc:`solvers`.
