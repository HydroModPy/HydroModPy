# Versions and stability

This site documents version {{ release }}. Published versions are listed on
[PyPI](https://pypi.org/project/hydromodpy/), and what each one changed is in the
{doc}`changelog <changelog>`.

## What a version number says

HydroModPy follows [Semantic Versioning](https://semver.org/). A pre-release adds a suffix of
[PEP 440](https://peps.python.org/pep-0440/), `a` for alpha, `b` for beta and `rc` for release
candidate, then a number. A development version ends in `.dev` and a number. The changelog lists,
under `Numbers`, the changes that move a stored or printed number.

## A project file

A project file is read strictly. A key that does not exist is refused with a sentence, and there
is no alias for an old name. `hmp config project.toml --upgrade` writes a copy of the file in the
names of today beside it, for the renames that HydroModPy records, and says what it changed. The
changes that a user must make by hand are on {doc}`/reference/changes`.

## A stored run

A run keeps the number of its storage format, today the first one. A run of a newer format than
the installed version is refused. When the format changes, older runs of this format are converted
while they are read, so a run is never rewritten. A run folder written before this format existed
is not read (`HMPY.E824`), see {doc}`/get-started/from-v2`. When a version is found to have written wrong numbers, the
runs it wrote go back to the label `exploratory` and name the defect
({doc}`/understand/what-validated-means`).

To compute a stored run again, use `hmp replay` ({doc}`/how-to/replay-a-run`). Any change of the
installed code, of the numeric packages or of a solver binary gives a new solution key, so the next
`hmp run` computes the project again ({doc}`/understand/can-i-check-what-was-run`).

## Which documentation to read

The version switcher in the header selects the site of another version. How to install a given
version is on {doc}`/get-started/install`. Version 1 stays on the tag `v1.0.0` of the repository.
