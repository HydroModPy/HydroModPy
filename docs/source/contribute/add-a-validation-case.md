---
run: empty
---

# Add a validation case

A validation case is a problem with an exact solution. It is written once, and the grid plays
it on every solver and mesh that its limits name. `validation_cases/grid.py` says what a case
is, and {doc}`../theory/validation` shows the results.

## Three steps

1. Write the exact solution, and check it by hand before any code: its boundary values, its
   units and that it satisfies the equation. Then write one file of
   `validation_cases/cases/`. The example is a confined strip under recharge.

   ```python
   """Steady flow between two fixed heads in a confined aquifer with recharge (400 x 50 m).

   Both heads stand above the top of the aquifer, so its transmissivity T = K b does not move and
   T h'' = -N. With a recharge N, the head is a parabola over the line between the two heads:

       h(x) = h_w + (h_e - h_w) x / L + N x (L - x) / (2 T)

   with h_w = 30 m, h_e = 25 m, K = 1e-4 m/s, b = 20 m, N = 1e-6 m/s and L = 400 m.
   Reference: Bear (1972), Dynamics of Fluids in Porous Media.
   """

   from __future__ import annotations

   import numpy as np

   from hydromodpy.model import Model
   from hydromodpy.model.initial import HeadRule
   from validation_cases.grid import Case, Comparison, Played
   from validation_cases.measures import along_a_strip
   from validation_cases.meshes import boundary_sides, box_grid
   from validation_cases.models import fixed_head, one_layer_model, steady_time

   LENGTH_M, WIDTH_M, CELL_M = 400.0, 50.0, 10.0
   TOP_M, BASE_M, K_M_S = 20.0, 0.0, 1.0e-4
   WEST_HEAD_M, EAST_HEAD_M, RECHARGE_M_S = 30.0, 25.0, 1.0e-6


   def exact(x: np.ndarray, t: np.ndarray, west: float, east: float) -> np.ndarray:
       """The head [m] at the abscissae x [m], the same at every time t."""
       along, span = x - west, east - west
       line = WEST_HEAD_M + (EAST_HEAD_M - WEST_HEAD_M) * along / span
       bulge = RECHARGE_M_S * along * (span - along) / (2.0 * K_M_S * (TOP_M - BASE_M))
       return np.tile(line + bulge, (np.size(t), 1))


   def build(h: float, mesh: str) -> Model:
       """The strip, cut in cells of h [m]."""
       grid = box_grid(mesh, LENGTH_M, WIDTH_M, h)
       sides = boundary_sides(grid)
       return one_layer_model(
           grid,
           ground=TOP_M,
           bottom=BASE_M,
           K=K_M_S,
           recharge=RECHARGE_M_S,
           time=steady_time(),
           initial=HeadRule("custom", WEST_HEAD_M),
           boundaries=(
               fixed_head("west", sides["west"], WEST_HEAD_M),
               fixed_head("east", sides["east"], EAST_HEAD_M),
           ),
       )


   def compare(played: Played) -> Comparison:
       """The errors of the head along the strip."""
       return along_a_strip(played, exact, LENGTH_M, WIDTH_M)


   # Twice the error measured at 10 m.
   LIMITS = {
       "modflow6": {"rms_error": 3e-6, "max_error": 4e-6, "row_spread": 1e-6},
       "modflow_nwt": {"rms_error": 2e-6, "max_error": 4e-6, "row_spread": 1e-6},
   }

   CASES = {
       "confined_recharge_1d": Case(
           id="confined_recharge_1d",
           title="Confined strip under recharge",
           source="Bear (1972)",
           needs=frozenset({"west", "east", "recharge", "head_rule", "steady_start"}),
           h=CELL_M,
           primary="rms_error",
           build=build,
           compare=compare,
           limits=LIMITS,
           order=None,
           why="the two-point flux is exact on a parabola, only the closure is left",
       )
   }
   ```

   `build` returns the Model for a cell size and a mesh, and `compare` returns named errors.

2. Add the file to the import and to the `CASES` line of `cases/__init__.py`.

3. Play it, then set the limits. A limit is twice the error measured when the case was
   written, and no smaller than 1e-6 m on a head.

   ```bash
   python -m validation_cases.run_cases --case confined_recharge_1d
   ```

The case fails when an error at the cell size `h` is over its limit, when the water balance is
off, or when the error does not fall fast enough at `h / 2`. When an order of convergence
means nothing, set `order=None` and say why, as here. To update the table of the
documentation, run every case and pass `--write`, which rewrites `results.json`.

`tests/validation/test_grid.py` plays the same grid under pytest.
