# Frozen documents

`v2.0.0-pre/current/` keeps documents written before the 2.0.0 tag that `tests/regression/frozen_runs/` does not hold. They are the `published.jsonl` of a run, a published copy with its `PUBLICATION.json` and `INSTALL.toml`, an install index with a station row, the plan of a `[sites]` project, a lockfile, three sidecars, the data cache database of the island and the one of a launched case, the trial series of a session, a sealed job with its chain report, and a site catalog.
`python -m tools.freeze_documents` writes them with their real writers on a synthetic island, with no network, in about 40 seconds.
The sealed job and its chain report were written by a pre-release of 2.0 through a capability `demo` that the generator then declared. HydroModPy no longer writes or reads a job directory, so no test reads them, and they stay as they are.
The tree weighs about 990 kB, and the two DuckDB files take 893 kB of it.
`v2.0.0-pre/expected.json` holds what the raw files say, read without the readers of HydroModPy, with the DuckDB and pyarrow versions that wrote them and one digest of the tree.
`test_frozen_documents.py` reads each document with the readers of today, on a copy outside the repository, so the digest fails if anything writes here.
A second generation changes the bytes of the DuckDB files, the plan date, the lockfile and the published copy, but not the values of `expected.json`.
The folder holds the documents written before the 2.0.0 tag and is written again at the tag only.
This version no longer reads four of these documents, and the table `REFUSALS` in the test holds one row for each: the lockfile (schema v1, the sentence names `hmp data lock`), the plan (schema v1, the sentence names `hmp project plan`), the journal of a run (schema v1, the sentence names `hydromodpy.published.v2`) and the data cache database (the scan names `hmp workspace clean --data-cache`).
One parametrized test plays each row on a copy and checks the raw file, the exception and the words of the sentence.
A second test reads `tests/unit/architecture/surface/cli_tree.tsv` and fails if a sentence of the table names a command or a flag that `hmp` does not have.
The same test file sorts the island sidecars into rows, user files and sidecars without a variable.
The database of a launched case has no reader and no test any more. `tools.freeze_documents` writes no database and refuses to write this folder.
The folder is checked in as it is, through `.gitignore` and `.gitattributes`, and the whitespace hooks of pre-commit skip it.
