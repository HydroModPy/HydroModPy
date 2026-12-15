# schema

The shapes that HydroModPy writes for a reader outside this process. They are the JSON Schema of the whole configuration, the sentence of each code that a check gives, the seal of a run and the licence of each data source. The package reads `core` and itself, so a document can be described without importing any science.

`seal.py` holds the seal of a run, at `manifest_version` 4 with a `profile`, and `lineage.py` holds its lineage block. `sources.py` gives the licence and the facts of each data source, and the state of a file a run read. `changes.toml` is the register of the numbers, defaults and keys that move, and `phrases.toml` gives the sentence of each check code, label value, label reason, check state and line of the method text of a run, in English and in French. `phrases.py` is its one reader.

`results/` holds the published JSON Schemas of the stored formats.

The page of the package in the developer docs lists the modules with the first line of their docstring and tells how the folders fit together.
