---
run: empty
---

# Install

HydroModPy needs Python 3.12 or 3.13. The version of this site is {{ release }}. Linux
on x86_64 is the supported platform; macOS (arm64) and Windows are best effort. The terrain
tools depend on `whitebox-workflows`, which publishes wheels for glibc 2.35 or newer on Linux
x86_64, macOS arm64 and Windows x64 only, so an older cluster cannot install it.

## Install the package

::::{tab-set}
:sync-group: os

:::{tab-item} Linux and macOS
:sync: unix

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install hydromodpy
```
:::

:::{tab-item} Windows
:sync: windows

In PowerShell:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install hydromodpy
```
:::

:::{tab-item} conda or micromamba
:sync: conda

You do not need a clone of the repository. The file `install/environment.yml` of the
repository is an environment with Python and the package with every functional extra:

```yaml
name: hydromodpy
channels:
  - conda-forge
dependencies:
  - python>=3.12,<3.14
  - pip
  - pip:
      - hydromodpy[all]
```

```bash
micromamba create -f environment.yml
micromamba activate hydromodpy
```

With conda, write `conda env create -f environment.yml` and `conda activate hydromodpy`. If
pip cannot find a wheel for one geospatial library on your platform, add that library under
`dependencies:` before the `pip:` entry: conda installs it first and pip keeps it.
:::

::::

The package installs one command, `hmp`. `python -m hydromodpy` is the same program. Check
the version:

```bash
hmp --version
```

To upgrade later, run `pip install --upgrade hydromodpy`.

## Get the solver executables

MODFLOW 6 and the other USGS programs are not part of the package. From this release on,
HydroModPy reads the USGS release 30.0, which holds MODFLOW 6.8.2, and downloads it into
`~/.cache/hydromodpy-cible/bin-30.0`. To fetch it now, for example before going offline:

```bash
hmp install-binaries
```

Each system archive is pinned by its SHA-256, and a download that does not match is refused.
The library `libmf6`, which the default runner of MODFLOW 6 loads, comes in the same archive.
The environment variable `HMP_BIN` points HydroModPy at another folder of
binaries, flat, with the file names `mf6`, `libmf6` and so on; when it is set, HydroModPy reads
that folder and `hmp install-binaries` fills it. The USGS publishes no build for an Intel Mac:
the command says so, and you build MODFLOW 6 yourself and set `HMP_BIN` to its folder.

A run does not download them. It stops with `HMPY.E403` and names the command, so run
`hmp install-binaries` once before the first run.

## Check the install

```bash
hmp doctor
```

`hmp doctor` prints one line per check, each with a state `ok`, `warn` or `ko`: the Python,
the package, every dependency and its version, the executables (their release, then the
version each program prints, `mf6` says 6.8.2), the projection database of `pyproj`, the
free disk of the project and of the cache, the runs of the project (a file changed after the
seal, a run whose process is gone), and the project file itself. It reaches no host and
starts no run. On a fresh machine the executables line says to run `hmp install-binaries`.

From Python:

```python
import hydromodpy

print(hydromodpy.__version__)
```

## In a container

Each version tag publishes a Docker image whose entry point is `hmp`, with the package, every
functional extra and the solver binaries already inside. {doc}`../guides/scale/run-in-docker` says
how to pull it and run a project.

## On a Windows server

Put the projects under a short root such as `D:\hmp\`. MODFLOW 6 and DuckDB open no path
longer than 259 characters, and a run writes up to 160 characters below its project folder,
so the project folder may hold 99 characters at most. A longer folder is refused when a run
takes its folder, before anything is computed.

Fill `HMP_BIN` once, from the service account, with `hmp install-binaries`. The runs only
read that folder, so it can be read-only for the account that starts them.

A run that was interrupted is recognised as dead from its host name and its process id. Give
the server a fixed host name, and with Docker pass `docker run --hostname hmp-<code>` with a
short code: a container that gets a new name at each start leaves every interrupted run dead.

A delivery destination on a network share is written as a UNC path, `\\server\share\folder`,
like a local one. Keep the project itself on a local disk and use the share only as a
destination, see {doc}`../guides/share/deliver-exports`.

## Optional extras

Add an extra between brackets: `pip install "hydromodpy[calibration,mesh]"`.

- `calibration`: `cma` and `cmaes`, for the CMA-ES variants of the search. The `optuna`
  sampler is in the base install.
- `mesh`: `gmsh`, for the triangle and Voronoi mesh engines.
- `petsc`: `petsc4py`, for the PETSc engine of the Boussinesq solver. PETSc itself comes from
  conda-forge in practice.
- `sftp`: `paramiko`, for the `sftp://` delivery of exports.
- `all`: `calibration`, `mesh` and `sftp`, the way a container installs them.

## Install troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `hmp: command not found` | The environment that holds the command is not active, or the folder of pip scripts is not on `PATH` (a `pip install --user`). | Activate the environment. Or call the module, which is the same program: `python -m hydromodpy --version`. On Windows the command is `.venv\Scripts\hmp.exe`. |
| `ImportError: ... cannot open shared object file` when `gmsh` or `rasterio` loads, on Linux | A system library is missing. The Dockerfile of the repository installs the GL, X and fontconfig libraries that gmsh loads and `libexpat1` for rasterio. | On Debian or Ubuntu: `sudo apt-get install libglu1-mesa libgl1 libxrender1 libxcursor1 libxfixes3 libxft2 libfontconfig1 libxinerama1 libgomp1 libexpat1`. |
| `HMPY.E205` from `hmp install-binaries` | The archive is downloaded from GitHub and the machine has no direct route to it. | Behind a proxy, set `HTTPS_PROXY`. Offline, download the executables elsewhere, copy them in one flat folder and set `HMP_BIN` to it. |
| `HMPY.E203`, a downloaded archive hashes to another digest than the pinned one | The file that arrived is not the one this release pins. HydroModPy keeps nothing of it. | Check the proxy and try again. Meanwhile set `HMP_BIN` to a folder of executables you trust. |
| The executables line of `hmp doctor` says `release <other>` | Another release sits in the binaries folder. | Run `hmp install-binaries --force`. |
| Pip builds a library for a long time, or fails on `rasterio` or `pyproj` | No wheel for your Python or platform. | Use the conda tab above and let conda-forge provide that library. |

## Next

Run something with the {doc}`quick start <index>`, then read {doc}`first-model` for what a run
writes.
