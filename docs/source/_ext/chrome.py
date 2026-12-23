"""What the theme does not do on its own.

- An image with a `<name>-dark.<ext>` file next to it is shown in both themes.
- A page with a figure loads the image lightbox.
- Pagefind indexes the article of each page only, with its door as a filter. The pages of the keys
  are left out: the search page looks for the keys on its own.
"""

from __future__ import annotations

from pathlib import Path

import keys
from docutils import nodes

DOORS = {"user-guide": "User guide", "understand": "User guide", "get-started": "User guide",
         "how-to": "User guide", "reference": "Reference", "theory": "Theory",
         "contribute": "Contribute", "about": "About", "index": "Home"}  # fmt: skip


def add_dark_twins(app, doctree) -> None:
    for image in list(doctree.findall(nodes.image)):
        uri = image["uri"]
        if "://" in uri or uri.startswith("data:") or "dark-light" in image.get("classes", []):
            continue
        light = Path(app.env.relfn2path(uri, app.env.docname)[1])
        if not light.with_name(f"{light.stem}-dark{light.suffix}").is_file():
            continue
        twin = image.deepcopy()
        twin["uri"] = uri[: -len(light.suffix)] + "-dark" + light.suffix
        image["classes"] += ["hmp-light", "dark-light"]
        twin["classes"] += ["hmp-dark", "dark-light"]
        image.parent.insert(image.parent.index(image) + 1, twin)


def on_page(app, pagename, templatename, context, doctree) -> None:
    if doctree is None or "body" not in context:
        return
    if doctree.next_node(nodes.figure) is not None:
        app.add_css_file("css/hmp-zoom-image.css")
        app.add_js_file("js/hmp-zoom-image.js")
    door = DOORS.get(pagename.split("/", 1)[0])
    if door and pagename not in keys.pages():
        context["body"] = (
            f'<div data-pagefind-body><span data-pagefind-filter="door:{door}" hidden></span>'
            f"{context['body']}</div>"
        )


def setup(app):
    app.add_css_file("css/hmp-site.css", priority=900)
    app.connect("doctree-read", add_dark_twins, priority=400)
    app.connect("html-page-context", on_page)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
