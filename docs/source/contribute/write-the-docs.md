# Write the docs

A page is one Markdown file in `docs/source/`. The menu is the folders, and a new file enters the
menu of its folder by itself. Two folders have a written order, `start/` and `theory/`: there, add
the name of the page to the list in `index.md`.

## See the result

```bash
pip install -e ".[docs]"      # once
make -C docs html             # then open docs/build/html/index.html
make -C docs html-strict      # a warning stops the build, as in CI
make -C docs check            # all that CI runs on a page and that is installed
```

`make check` compares the pages with the last commit. `PAGE=first-model` plays the Python of one
page only.

## Add a page

Create the file, for example `docs/source/guides/build/my-task.md`. It starts with its title:

````text
# Do my task

One sentence that says when to use this page.

```toml
[model]
K = "5e-5 m/s"
```
````

A guide gives the steps and one block to copy. It names the keys and links them. Their defaults
and bounds are on the generated pages, so do not copy them.

## Edit a page

The build checks each `toml` block: an unknown key or a bad value stops it, and the message gives
the page, the line and the nearest key. A block that belongs to another file than a project file
opens with ```` ```toml other-file ````.

The tests play the Python blocks of a page in an empty folder. When a page needs something else,
write it at the top of the file:

```yaml
---
run: starter        # the project of `hmp init` is in the folder
---
```

```yaml
---
run: never
reason: it needs a cluster
---
```

`tests/scenarios/test_doc_pages.py` lists the other words `run` takes.

## Move or delete a page

Move or delete the file, then:

```bash
make -C docs redirects
```

It writes the line of a moved page in `docs/source/redirects.txt`, old address then new one. For a
deleted page it names the address, and you write the line with the page to read instead. Pass
`BASE=<commit>` when the move is already committed. The build names the links that are now broken.

## Link things

| To show | Write |
|---|---|
| a page | ``{doc}`/guides/calibrate/calibrate-k` `` |
| a key | ``{toml}`model.K` `` |
| an equation | `$$ ... $$ (eq-my-name)`, then ``{eq}`eq-my-name` `` |
| a reference | an entry in `theory/references.bib`, then ``{cite:p}`its-key` `` |
| a figure | a script in `theory/figures/`, then the block below |
| a symbol | an entry in `theory/symbols.yaml`, then its id in the `{hmp-notation}` block of the page |

The block of a figure:

````text
```{eval-rst}
.. plot:: theory/figures/my_figure.py
   :alt: What the figure shows, for who cannot see it.
   :caption: What to read in it.
```
````

A theory page has more rules, on {doc}`write-a-theory-page`.

## What is generated

Do not write by hand what the code says. The parameter pages, the commands, the registries, the
validation matrix and the citations are made by the files of `docs/source/_ext/`. To change the
text of a key, change its description in the code.
