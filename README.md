# HydroModPy

Catchment-scale shallow groundwater modelling. One TOML project file drives MODFLOW 6,
MODFLOW-NWT and the in-process Boussinesq solver on the same catchment hydrology, and every
run writes plain files that pandas, xarray and zarr read without HydroModPy installed.

[![PyPI](https://img.shields.io/pypi/v/hydromodpy.svg)](https://pypi.org/project/hydromodpy/)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue.svg)](https://www.python.org/)
[![License: EPL-2.0](https://img.shields.io/badge/license-EPL--2.0-green.svg)](https://opensource.org/licenses/EPL-2.0)
[![Documentation](https://img.shields.io/badge/docs-docs.hydromodpy.fr-blue.svg)](https://docs.hydromodpy.fr/)

## Install

```bash
pip install hydromodpy
```

or with conda, from a checkout or a clone, `conda env create -f install/environment.yml`.
The functional extras are `[calibration]` (CMA and CMA-ES), `[mesh]` (gmsh),
`[petsc]` (the PETSc Boussinesq engine),
`[sftp]` (delivery of a run), and `[all]` for all of them.

The solver executables are not in the wheel. `hmp install-binaries` downloads the USGS
release (MODFLOW 6.8.2) once into the folder that `hmp doctor` names, checking each
archive against the SHA-256 pinned in the package. `hmp doctor` then prints one line
per check of the installation: packages, executables, projections, disk, runs.

## First run

`hmp init .` writes a `project.toml` that starts from: a synthetic catchment, one steady
period then a year of monthly recharge, solved offline in a few seconds. Then:

```bash
hmp run project.toml
```

The run lands in its own folder under `runs/`, named after the run:

```text
runs/demo/
├── config.toml        the project as it was played
├── fields.zarr/       field arrays (head, water_table_depth, ...)
├── tables/            Parquet tables (budgets, metrics, ...)
├── figures/           the figures drawn at the end of the run
├── provenance.json    versions, inputs, solver binaries, image
├── manifest.json      the seal, one digest per file, written last
└── outcome.json       status, dates, error
```

Browse it from the command line with `hmp status`, `hmp show runs/demo` and
`hmp show runs/demo water_table_depth`, or read it from a script:

```python
import hydromodpy as hmp

run = hmp.run(hmp.config.load("project.toml"))
run.field("water_table_depth").isel(time=-1)  # an xarray.DataArray, in metres
run.table("budgets")  # a pandas.DataFrame
```

A run whose inputs and options give an already completed run is not solved again: the
existing run comes back. `hmp run project.toml --force` computes it again.

## Examples

`hmp example` lists the example projects, and `hmp init myfolder --example NAME` copies
one into a folder you can play. The examples live in `examples/projects/` of the
repository; the release archive of your version carries them.

## Documentation

The full documentation is at [docs.hydromodpy.fr](https://docs.hydromodpy.fr/): the
parameter reference generated from the code, every `hmp` command, the theory pages with
their validation against analytical solutions, and the contributor handbook.

## How to cite

If HydroModPy supports your work, cite the technical note below; the BibTeX entry is in
[`CITATION.cff`](CITATION.cff), and the concept DOI
[10.5281/zenodo.22141925](https://doi.org/10.5281/zenodo.22141925) names every version.

Gauvain, A., Abhervé, R., Boivin, B., and co-authors (2026). Technical note: HydroModPy
(v1.0), a Python toolbox for deploying catchment-scale shallow groundwater models.
Hydrology and Earth System Sciences, 30(17), 5571-5592. https://doi.org/10.5194/hess-30-5571-2026

## Contributing and security

Bug reports and pull requests are welcome; see
[CONTRIBUTING.md](CONTRIBUTING.md). Released versions are listed in
[CHANGELOG.md](CHANGELOG.md). Security issues go to a private advisory, as
[SECURITY.md](SECURITY.md) describes.

## License

HydroModPy is released under the [Eclipse Public License 2.0](https://opensource.org/licenses/EPL-2.0),
see [LICENSE](LICENSE).
