# Write the docs

The site is a Sphinx project in `docs/source/`, written mostly in MyST Markdown. Pages written
by hand explain. Everything a list in the code already says is generated when the site is
built, so a page never copies it.

## Build

Install the extra once with `pip install -e ".[docs]"`, then:

```bash
make -C docs html          # build, then the search index
make -C docs html-strict   # warnings are errors, as in CI
make -C docs linkcheck
```

The build is parallel. The site is large, so keep `-j auto` when you call sphinx yourself.

## What is generated

Each file of `docs/source/_ext/` makes one kind of thing.

| Directive or role | What it shows |
|---|---|
| `hmp-section` | the keys of one section of the project file, on the pages of `reference/parameters/` |
| `{toml}` | a link from a key named in a sentence to its row, and a build error when the key is unknown |
| `hmp-registry NAME` | one row per name of a registry, such as the solvers or the metrics |
| `hmp-cli` | the commands of `hmp`, read from the parser |
| `hmp-notation PAGE` | the symbols of a theory page |
| `hmp-validation` | the matrix of the validation cases, from `validation_cases/results.json` |
| `hmp-citation`, `hmp-authors`, `hmp-studies` | the About pages, from `CITATION.cff` and YAML files |

So when you name a key of the project file in a sentence, write it as ``{toml}`model.K` ``.
When you add an option, write its description and unit in its `Field`: the reference shows it.

## Write

Keep a page to what a reader does or must know. The blocks of Python are played by
`tests/scenarios/test_doc_pages.py`, so a new page with such a block needs a row in its `FOLDERS`,
or its reason in `NOT_PLAYED`. No test plays the blocks of TOML: play yours before you commit it.
A theory page has its own rules in {doc}`write-a-theory-page`.

A page that moves gets a line in `docs/source/redirects.txt`, old path then new path, so old
links still work. After a build, this command reads the page list of the site online and names
each page that would be lost:

```bash
python docs/publish.py links docs/build/html
```

## Check

CI builds with warnings as errors, checks the spelling with `typos` and the house style with
Vale (`.vale.ini`, `styles/HydroModPy/`), and checks the links of the built site every week.

```bash
typos docs/source README.md CONTRIBUTING.md SECURITY.md
vale docs/source README.md
```
