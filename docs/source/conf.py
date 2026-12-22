"""Sphinx configuration. The build reads the installed HydroModPy: there is no stub."""

from __future__ import annotations

import datetime
import logging
import os
import shutil
import sys
import tomllib
import warnings
from pathlib import Path

from cycler import cycler
from sphinx.util import logging as sphinx_logging

import hydromodpy

# The tree of the package, not the folder of this file: the pages also build from a copy.
ROOT = Path(hydromodpy.__file__).resolve().parents[1]
sys.path[:0] = [str(Path(__file__).parent / "_ext"), str(ROOT)]
# docutils still uses optparse on Python 3.13; parallel builds fork.
warnings.filterwarnings("ignore", message="The frontend.Option")
warnings.filterwarnings("ignore", message=".*use of fork.*")

project = "HydroModPy"
author = "A. Gauvain, R. Abhervé"
copyright = f"2021-{datetime.date.today().year}, HydroModPy contributors"
release = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
version = ".".join(release.split(".")[:2])
# The deploy builds one version at a time and names it, a local build is the trunk.
current = os.environ.get("HMP_DOC_VERSION") or "main"

# The last eight are `_ext/`, one file per generated thing.
# fmt: off
extensions = [
    "myst_parser", "sphinx_design", "sphinx_copybutton", "sphinx.ext.mathjax",
    "sphinx.ext.autodoc", "sphinx.ext.napoleon", "sphinx.ext.graphviz", "sphinx.ext.intersphinx",
    "matplotlib.sphinxext.plot_directive", "sphinxcontrib.bibtex", "sphinx_favicon",
    "sphinx_sitemap", "sphinxext.opengraph", "sphinxext.rediraffe",
    "keys", "parameters", "registries", "cli", "validation", "notation", "about", "chrome",
]
# fmt: on
# The dates of the pages come from git, so a copy outside a clone has none.
if any((p / ".git").exists() for p in Path(__file__).resolve().parents):
    extensions.append("sphinx_last_updated_by_git")

source_suffix = [".rst", ".md"]
templates_path = ["_templates"]
language = "en"
numfig = True
smartquotes = False
default_role = "literal"  # docstrings write `name` for code
suppress_warnings = ["myst.header", "design.card_legacy"]

# fmt: off
myst_enable_extensions = [
    "colon_fence", "deflist", "dollarmath", "attrs_inline", "attrs_block", "substitution",
    "html_image",
]
# fmt: on
myst_heading_anchors = 3
myst_substitutions = {
    "release": release,
    "version_badge": (
        f"[![version](https://img.shields.io/badge/version-{release}-f59e0b?style=flat-square)]"
        f"(https://pypi.org/project/hydromodpy/{release}/)"
    ),
}

napoleon_google_docstring = False
napoleon_numpy_docstring = True
napoleon_use_rtype = False
autodoc_member_order = "groupwise"
autodoc_typehints = "description"
autodoc_typehints_description_target = "documented"
add_module_names = False
maximum_signature_line_length = 70

# Figures of the theory pages, drawn at build time. One color cycle (Okabe-Ito).
plot_working_directory = str(ROOT)
plot_include_source = False
plot_html_show_source_link = False
plot_html_show_formats = False
plot_formats = [("png", 150)]
plot_apply_rcparams = True
# fmt: off
plot_rcparams = {
    "figure.figsize": (6.4, 3.6), "figure.dpi": 150, "font.size": 10, "savefig.bbox": "tight",
    "axes.spines.top": False, "axes.spines.right": False, "axes.grid": True, "grid.alpha": 0.3,
    "axes.prop_cycle": cycler(
        color=["#0072B2", "#D55E00", "#009E73", "#CC79A7", "#E69F00", "#56B4E9", "#000000"]
    ),
}
# fmt: on

if shutil.which("dot") is None and (Path(sys.executable).parent / "dot").exists():
    graphviz_dot = str(Path(sys.executable).parent / "dot")

intersphinx_mapping = {
    "python": ("https://docs.python.org/3", None),
    "numpy": ("https://numpy.org/doc/stable/", None),
    "pandas": ("https://pandas.pydata.org/docs/", None),
    "matplotlib": ("https://matplotlib.org/stable/", None),
    "xarray": ("https://docs.xarray.dev/en/stable/", None),
}

bibtex_bibfiles = ["theory/references.bib"]
bibtex_default_style = "alpha"
bibtex_reference_style = "author_year"

# Old page -> new page. A moved or deleted page gets one line.
rediraffe_redirects = "redirects.txt"
rediraffe_template = "_templates/redirect.html"

# Served at https://docs.hydromodpy.fr/ with one folder per version. Only main is indexed.
html_baseurl = "https://docs.hydromodpy.fr/main/"
html_context = {"default_mode": "auto", "hmp_noindex": current != "main"}
sitemap_url_scheme = "{link}"
ogp_site_url = html_baseurl
ogp_site_name = "HydroModPy"
ogp_image = html_baseurl + "_static/social-card.png"
ogp_image_alt = "HydroModPy"
ogp_use_first_image = True
git_last_updated_timezone = "Europe/Paris"
html_last_updated_fmt = "%Y-%m-%d"
# Pinned: Sphinx points at mathjax@4, which follows every 4.x release.
mathjax_path = "https://cdn.jsdelivr.net/npm/mathjax@4.1.3/tex-mml-chtml.js"

# fmt: off
favicons = [
    {"rel": "icon", "href": "logoHydroModPy.png", "type": "image/png", "sizes": "64x64"},
    {"rel": "icon", "href": "logoHydroModPy.ico", "type": "image/x-icon", "sizes": "16x16 32x32 48x48"},
    {"rel": "apple-touch-icon", "href": "apple-touch-icon.png", "sizes": "180x180"},
]
# fmt: on

html_theme = "pydata_sphinx_theme"
html_title = f"HydroModPy {release}"
html_favicon = "_static/logoHydroModPy.png"
html_logo = "_static/logoHydroModPy_long.png"
html_static_path = ["_static"]
html_copy_source = False
html_show_sourcelink = False
html_sidebars = {"index": [], "**": ["sidebar-nav-bs"]}
# The parameter pages need the width more than a contents list.
# fmt: off
WITH_CONTENTS = (
    "index", "user-guide/**", "understand/**", "get-started/**", "how-to/**", "theory/**",
    "contribute/**", "about/**", "reference/*",
)
_logo = {"image_light": html_logo, "image_dark": "_static/logoHydroModPy_long_dark.png"}
_github = "https://github.com/HydroModPy/HydroModPy"
html_theme_options = {
    "logo": _logo | {"alt_text": "HydroModPy - Home"},
    "navbar_start": ["navbar-logo"], "navbar_center": ["navbar-nav"],
    "navbar_end": ["theme-switcher", "version-switcher", "navbar-icon-links"],
    "navbar_align": "content", "header_links_before_dropdown": 7,
    "switcher": {"json_url": "https://docs.hydromodpy.fr/switcher.json", "version_match": current},
    "check_switcher": False, "show_version_warning_banner": True,
    "show_nav_level": 1, "navigation_depth": 3, "show_toc_level": 2, "navigation_with_keys": False,
    "secondary_sidebar_items": {pattern: ["page-toc"] for pattern in WITH_CONTENTS},
    "pygments_light_style": "a11y-high-contrast-light",
    "pygments_dark_style": "a11y-high-contrast-dark",
    "footer_start": ["copyright"], "footer_center": ["last-updated"], "footer_end": [],
    "use_edit_page_button": False, "icon_links_label": "HydroModPy Resources",
    "icon_links": [
        {"name": "GitHub", "url": _github, "icon": "fa-brands fa-github", "type": "fontawesome"},
        {"name": "Issues", "url": f"{_github}/issues", "icon": "fa-solid fa-bug", "type": "fontawesome"},
    ],
}
# fmt: on
copybutton_prompt_text = r">>> |\$ |In \[\d+\]: | {2,5}\.\.\.:"
copybutton_prompt_is_regexp = True
copybutton_only_copy_prompt_lines = False


def _unreachable_site_is_no_warning(record: logging.LogRecord) -> bool:
    """The outage of a site of `intersphinx_mapping` is no fault of these pages."""
    if str(record.msg).startswith("failed to reach any of the inventories"):
        record.levelno, record.levelname = logging.INFO, "INFO"
    return True


def setup(app):
    app.add_config_value("hmp_root", str(ROOT), "env")
    log = sphinx_logging.getLogger("sphinx.ext.intersphinx").logger
    log.addFilter(_unreachable_site_is_no_warning)
