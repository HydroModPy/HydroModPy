# The documentation site. It reads the installed HydroModPy, with its `docs` extra.
SPHINXBUILD ?= python -m sphinx
SPHINXOPTS  ?= -j auto
BUILDDIR    ?= build
BUILD       = $(SPHINXBUILD) $(SPHINXOPTS) -d $(BUILDDIR)/doctrees source
# The search of the site (_templates/search.html) loads the index Pagefind writes.
PAGEFIND    = python -m pagefind --site $(BUILDDIR)/html --quiet \
              --exclude-selectors ".headerlink" --exclude-selectors "button" \
              --exclude-selectors ".math"

html:
	$(BUILD) -b html $(BUILDDIR)/html
	$(PAGEFIND)

html-strict:
	$(BUILD) -W --keep-going -b html $(BUILDDIR)/html
	$(PAGEFIND)

linkcheck:
	$(BUILD) -b linkcheck $(BUILDDIR)/linkcheck

livehtml:
	sphinx-autobuild --watch ../hydromodpy --watch ../validation_cases -b html source $(BUILDDIR)/html

clean:
	rm -rf $(BUILDDIR)

.PHONY: html html-strict linkcheck livehtml clean
