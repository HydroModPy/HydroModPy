# The documentation site. It reads the installed HydroModPy, with its `docs` extra.
SPHINXBUILD ?= python -m sphinx
SPHINXOPTS  ?= -j auto
BUILDDIR    ?= build
BASE        ?= HEAD
PAGE        ?=
BUILD       = $(SPHINXBUILD) $(SPHINXOPTS) -d $(BUILDDIR)/doctrees source
# The search of the site (_templates/search.html) loads the index Pagefind writes.
PAGEFIND    = python -m pagefind --site $(BUILDDIR)/html --quiet \
              --exclude-selectors ".headerlink" --exclude-selectors "button" \
              --exclude-selectors ".math"

html:
	$(BUILD) -b html $(BUILDDIR)/html
	$(PAGEFIND)

# -E reads every page again: a page that links to a deleted one was read before, and only a
# fresh read finds its broken link.
html-strict:
	$(BUILD) -E -W --keep-going -b html $(BUILDDIR)/html
	$(PAGEFIND)

# A page moved since BASE gets its line in source/redirects.txt, a page deleted is named.
redirects:
	python pages.py redirects --base $(BASE)

# All that CI runs on a page and that is installed. PAGE=guides/scale/cluster plays one page only.
check:
	python pages.py check --base $(BASE) --page "$(PAGE)" --built $(BUILDDIR)

linkcheck:
	$(BUILD) -b linkcheck $(BUILDDIR)/linkcheck

livehtml:
	sphinx-autobuild --watch ../hydromodpy --watch ../validation_cases -b html source $(BUILDDIR)/html

clean:
	rm -rf $(BUILDDIR)

.PHONY: html html-strict redirects check linkcheck livehtml clean
