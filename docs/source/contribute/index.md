# Contribute

This part is for who changes the code of HydroModPy. It assumes you know Python and the
library as a user, and it does not assume an AI assistant. Each concept lives in one file
that reads from top to bottom, and each family of things you can add is a dict at the end
of its file.

Start with {doc}`quick-start`, then read {doc}`architecture` once. The `add-*` pages each show
one addition written and run for real.

```{toctree}
:maxdepth: 1
:caption: Start

quick-start
architecture
tests
```

```{toctree}
:maxdepth: 1
:caption: Add something

add-a-metric
add-a-solver
add-a-data-source
add-a-boundary-condition
add-a-figure
add-a-calibration-method
add-an-export
add-a-validation-case
```

```{toctree}
:maxdepth: 1
:caption: Reference for contributors

the-run-folder
serve-hydromodpy
write-the-docs
write-a-theory-page
release
```

Report bugs and ask for features in the
[issues](https://github.com/HydroModPy/HydroModPy/issues) of the repository. A commit is one
line in the form of [Conventional Commits](https://www.conventionalcommits.org/), at most 72
characters, with the types `feat`, `fix`, `refactor`, `tests`, `docs`, `examples` and `chore`.
Contributions are released under the
[Eclipse Public License 2.0](https://opensource.org/licenses/EPL-2.0).
