# TOML parameters

One page per section of a project file. `hmp explain model.K` prints the same information for one
key, and {doc}`grammar` says how a file is written.

A schema of the whole file is served at [`_static/hydromodpy-schema.json`](https://docs.hydromodpy.fr/main/_static/hydromodpy-schema.json)
for editors that complete TOML. `hmp schema` prints the same one.

```{toctree}
:maxdepth: 1

grammar
study
run
site
data
mesh
model
solver
transport
calibration
figures
export
sites
```
