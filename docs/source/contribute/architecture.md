# Architecture

HydroModPy is a set of functions a scientist calls in a script. The TOML file only holds the
arguments of these functions, one section for each options class, so `hmp run project.toml`
does `run(load("project.toml"))`.

## The layers

The order of the tree is the order of the layers. An entry reads only the entries above it
and the members of its own row. The facade `hydromodpy/__init__.py` and `__main__.py` read
anything.

```text
hydromodpy/
  __init__.py   the facade: the names a script uses
  errors units time platform io budget call fields store scoring registry options
  events screen what a run says while it works, and how a terminal shows it
  grid          cells, faces, centres, areas, location
  terrain/      DEM, synthetic sites, D8, delineation
  mesh/         mesh engines that return a Grid
  data/         data sources, one function per source
  model/        Model (frozen, read-only arrays, SI units) and its options
  solvers/      the contract, solve, and one folder per family of solvers
  runs/         the run folder: record, Zarr fields, Parquet tables, DuckDB index
  calibration/  figures/
  config/       load, schema and checks of a project file
  pipeline/     the steps of a run, as plain functions
  campaign/  api/  cli/
```

The order keeps the science readable from the bottom up. A solver can use the Model and the
grid, but never a run folder, so it works on a Model you built by hand. It also removes
import cycles. `tests/architecture/test_layers.py` reads every import, including the ones
inside functions, and its failure names the import to move.

## The rules

1. A file holds one concept and reads from top to bottom. No file goes over 1 500
   lines of code. Docstrings, comments and blank lines do not count.
   A `# %% title` line opens each section, so an editor such as VS Code or Spyder jumps from
   one to the next. A file above 600 lines must have sections, and
   `tests/architecture/test_sections.py` checks it.
   The order is constants, options, the steps of the work, rules, registry. In `data/`, each
   source is one section with its options, its private functions and its public function.
2. An entry reads only the entries above it in the tree.
3. A concept has one definition, in the file that computes it: the function, its Pydantic
   options class with units and bounds in `Field`, and its line in the dict at the end of the
   file. The TOML schema, the docs, the command line and the refusals read that class.
   Every number a user could want to change is a key of that class, declared with
   `user(...)`, `expert(...)` or `dev(...)`, and its page of the docs is written from there.
   Keys that depend on one another are declared there too, see below.
4. The `Model` is what every solver reads. It is a frozen dataclass in SI units, with
   read-only arrays and no method. A hypothesis is
   `dataclasses.replace(model, K=...)`.
5. A registry is a dict literal at the end of the file of its concept, such as `METRICS`,
   `SOLVERS` or `FIGURES`. The `__init__.py` of the folder gathers the dicts in one line, and
   `registry.with_plugins` adds the entry points. Nothing registers at import.
6. A science module imports numpy, the standard library and a neighbour of its folder.
   flopy, scipy, matplotlib, gmsh and xarray are imported inside the function that needs
   them, so `import hydromodpy` stays fast.
7. No global state: no `global`, no module-level value written after import, no environment
   variable written during a run.
8. No re-export. The root `__init__.py` is the facade. The `__init__.py` of a folder may
   expose names of its own modules, never of another folder.
9. No `Protocol` or `ABC` with one implementation.
10. At most ten `if TYPE_CHECKING:` blocks in the whole tree.
11. A name is written in one place: a metric name is its key in `METRICS`, a solver name its
    key in `SOLVERS`. Code reads the dict.
12. No module `__getattr__` outside the root.
13. No module, class or function named with manager, handler, provider, service or helper.
14. Only input and output takes a `Call`: a data source, a solve, the record of a run.
    Science never does. `Call` bounds or observes a run and holds no science value.
15. Two runs may run in two threads of one process. A run writes no environment variable,
    and changes neither the working directory, the matplotlib state, the warning filters, the
    loggers nor the signal handlers. The one value kept outside of the arguments is the open step
    of `events.py`, a `ContextVar`, which each thread has for itself.
16. No `_private` name is read from another entry of the tree.
17. A solver name appears only in `solvers/` and in the TOML.
18. A function receives its typed section, never the whole configuration, outside `config/`,
    `pipeline/`, `campaign/`, `api/` and `cli/`.
19. A warning for the user is `events.warn(text)`, and a fact worth a line of the log is
    `events.note(text)`. The listeners of the run decide where the text goes, so `logging` is
    never imported and only the command line prints. `registry.py`, `io.py` and `platform.py`
    raise a Python warning, which the command line hands to the run.

## The keys of a project

A key says all there is to know about it in one place, and the refusals, `hmp explain`, the JSON
schema an editor reads and the page of the key are made from it.

```text
class Options(options.Options):
    """[mesh.example] what this table sets, in one sentence."""

    ties = (
        needs("slope", "length"),
        refuses("depth", "layers", why="which already set the depth"),
        rises("smallest", "largest"),
    )

    length: Length | None = user(None, unset="the size of the cell", description="...")
    closure: Length = expert(1e-3, gt=0, description="...")
    corner_angle: float = dev(20.0, unit="degrees", gt=0, lt=90, description="...")
```

- `user` is a choice of the study: a property, a date, a source.
- `expert` changes how the result is computed: a tolerance, a scheme, a threshold.
- `dev` is for someone who works on the method. Its default holds for every known case.

The numbers of one algorithm go together in a table of their own, a `Numbers` class, and the
function receives it as an argument. A unit, a physical constant, the coefficient of a published
law or the code of a file format is not a choice. It stays in the code, with a line in
`tests/architecture/fixed_numbers.tsv` that says why, and
{doc}`../reference/parameters/numbers` shows them all. `tests/architecture/test_numbers.py`
refuses a number that is neither.

The rules between keys have one form each:

| Rule | Written as |
|---|---|
| One key means nothing without another | `needs("a", "b")`, or `needs_one("a", "b", "c")` |
| Two keys do not go together | `refuses("a", "b")` |
| Values that must grow | `rises("a", "b")` |
| The keys that belong to one choice | `choices` |
| Anything else inside a table | a Pydantic validator, whose docstring is the rule in one sentence |
| A rule between two sections | a function of `config/check.py` |

## The path of one run

`pipeline/run.py` holds the whole order, and reading `run` then `_play` in it is the fastest
way into the library.

1. `config.load` lays the files and the `--set` values over one another and validates them
   with the options classes. The result is a project.
2. A run folder of `runs/` is claimed, so two processes never write in the same one, and the
   project is written in it.
3. The site is built (DEM, outlet, catchment), then the data of `[data]` are loaded, and the
   mesh is made.
4. The solution key is computed from what the numbers depend on. When a completed run has the
   same key, the new folder goes away and that run is returned.
5. The Model is built. The flow is solved, then each transport on that flow.
6. The results are written, the profile and the README, and the run is sealed. A sealed run
   does not change.

`[run] chunk` cuts the time in windows, and each window is a run of its own that starts from
the last state of the one before. A run made by a calibration trial goes through the same
function, with the Model already built.

{doc}`the-run-folder` describes what step 6 leaves on disk.
