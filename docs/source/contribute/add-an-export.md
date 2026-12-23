---
run: empty
---

# Add an export

An export format is a `Format`: a suffix, what it can hold, and one function that writes the
files. A format can come from your own package, without any change in the library. The same
mechanism, an entry point, serves every registry that accepts plugins.

## The package

Two files make a package that writes the field of a run as `x y value` lines. The first
is `pyproject.toml`.

```toml other-file
[build-system]
requires = ["setuptools>=77"]
build-backend = "setuptools.build_meta"

[project]
name = "hmp-xyz"
version = "0.1"
dependencies = ["hydromodpy"]

[project.entry-points."hydromodpy.export.format"]
xyz = "myxyz:XYZ"

[tool.setuptools]
packages = ["myxyz"]
```

The second is `myxyz/__init__.py`.

```python
"""A field as text, one line `x y value` for each cell."""

import numpy as np

from hydromodpy.runs.formats import Format, WriteContext, path_of


def write_xyz(ctx: WriteContext) -> list:
    """One file per instant: the cell centres and the value of the first layer."""
    data, files = ctx.reduced.data, []
    for k, label in enumerate(ctx.reduced.labels):
        values = np.asarray(data.values[k], dtype=float).reshape(-1, ctx.grid.n_cells)[0]
        path = path_of(ctx, label)
        np.savetxt(path, np.column_stack([ctx.grid.centres, values]), fmt="%.3f")
        files.append(path)
    return files


XYZ = Format(".xyz", ("field",), "one", (), False, write_xyz, "A field as x y value lines.")
```

Install it, then export the run `demo` of {doc}`quick-start`:

```bash
pip install -e .
hmp export ~/demo/runs/demo head --format xyz
```

`reduced` is what the request reduced to, a `DataArray` of instants, layers and cells for a
field. `path_of` names the file, and it takes the label of the instant when the format writes
one file per instant.

## The entry point groups

`hydromodpy/registry.py` lists the groups in `GROUPS`, each named `hydromodpy.<group>`. The
name of the entry point is the name the registry serves. A name the library already ships is
ignored with a warning, two plugins with one name serve neither, and a plugin that fails to
import is noted and never raises.

`hydromodpy_annex/` is a package of this kind in the repository: it declares two export
formats, `stac` and `prov`. The annex may import the library, the library never imports the
annex.

To make a format part of the library instead, write it in `runs/formats.py`, add its line to
`FORMATS`, and check that `tests/ports/test_export.py` passes.
