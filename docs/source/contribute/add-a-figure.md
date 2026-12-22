# Add a figure

A figure is a function whose first argument is what it draws: a `run`, a calibration
`session` or the table of sites of a campaign. Its other arguments are its options. So a
figure needs no declaration besides its line in the `FIGURES` of its family.

A figure for one project stays a function of your script. It takes the run and reads what it
wants. To make it part of the library, do this in a file of `hydromodpy/figures/`.

## Three steps

1. Write the function. Annotate each option with its type and one sentence, which is how
   `hmp figure` and the refusals describe it. The example goes in `figures/profiles.py`.

   ```text
   def depth_histogram(
       run: Run,
       *,
       time: Annotated[str | None, "a date of the run, the last step when unset"] = None,
       bins: Annotated[int, "the number of bars"] = 20,
   ) -> Figure:
       """The water table depth of the cells of the catchment at one time."""
       depth = run.field("water_table_depth")
       depth = depth.isel(time=-1 if time is None else run.period(time))
       values = np.asarray(depth.values, dtype=float).reshape(-1)[zone_cells(run)]
       fig, axes = theme.new_figure("single", 2.5)
       ax = axes[0, 0]
       ax.hist(values[np.isfinite(values)], bins=bins, color=theme.COLOURS["simulated"])
       theme.dress(ax, xlabel="Water table depth (m)", ylabel="Cells", grid=True)
       return fig
   ```

   `theme` holds the sizes and colours of every figure, and `zone_cells` the cells of the
   catchment.

2. Add its line to the `FIGURES` at the end of the file, and add the name to the imports and
   `__all__` of `figures/__init__.py` so a script can call `hmp.figures.depth_histogram`.

3. Draw it:

   ```bash
   hmp figure runs/nancon_intermittence_mf6 depth_histogram --set bins=30
   ```

   The file goes to `runs/<name>/figures/`, and `[figures.draw]` accepts the name with the same
   options.

A test draws a figure of a small run and checks the numbers it shows, not the pixels. See the
`tests/unit/test_figures_*.py` files. The figures of the library are on
{doc}`../reference/figures`.

A plugin package declares a figure as an entry point of the group `hydromodpy.figure`, see
{doc}`add-an-export`.
