"""What the documentation site needs around the pages of one version.

https://docs.hydromodpy.fr holds one folder per version: `main`, `dev` and the releases. The menu
of the versions reads `switcher.json` at the root of the site, and the address of a page that is
online must stay good when `main` is replaced.

    python docs/publish.py root site-root v2.1.0 --online main,dev,v2.0.2 --remove remove.txt
    python docs/publish.py links docs/build/html      # reads the page list of the site online
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import urllib.request
from pathlib import Path

SITE = "https://docs.hydromodpy.fr"
TRUNKS = ("main", "dev")
RELEASE = re.compile(r"v(\d+)\.(\d+)(?:\.(\d+))?")


def is_kept(name: str) -> bool:
    """`main`, `dev` and the releases. A pre-release such as v2.1.0rc1 is not kept."""
    return name in TRUNKS or RELEASE.fullmatch(name) is not None


def in_order(names: set[str]) -> list[str]:
    """The trunks, then the releases from the newest to the oldest."""
    releases = sorted(
        names - set(TRUNKS),
        key=lambda name: [int(n or 0) for n in RELEASE.fullmatch(name).groups()],
        reverse=True,
    )
    return [name for name in TRUNKS if name in names] + releases


def switcher(names: list[str]) -> list[dict]:
    """The versions as the theme reads them: a list, with one preferred entry."""
    return [
        {"name": name, "version": name, "url": f"{SITE}/{name}/"}
        | ({"preferred": True} if name == "main" else {})
        for name in names
    ]


def write_root(folder: Path, version: str, online: set[str]) -> list[str]:
    """The files of the root of the site. Gives the folders of old pre-releases to remove."""
    shutil.copytree(Path(__file__).parent / "root", folder, dirs_exist_ok=True)
    kept = in_order({name for name in online | {version} if is_kept(name)})
    text = json.dumps(switcher(kept), indent=2) + "\n"
    (folder / "switcher.json").write_text(text, encoding="utf-8")
    return sorted(name for name in online if re.match(r"v\d", name) and not is_kept(name))


def lost_pages(sitemap: str, built: Path) -> list[str]:
    """The pages of the sitemap of `main` that are neither a page nor a redirect of this build."""
    pages = re.findall(rf"<loc>{re.escape(SITE)}/main/([^<]*)</loc>", sitemap)
    if not pages:
        raise ValueError(f"no page of {SITE}/main/ in the sitemap")
    return [page for page in pages if not (built / (page or "index.html")).is_file()]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    verbs = parser.add_subparsers(dest="verb", required=True)
    root = verbs.add_parser("root", help="write the files of the root of the site")
    root.add_argument("folder", type=Path)
    root.add_argument("version")
    root.add_argument("--online", default="", help="folders of the site, with commas")
    root.add_argument("--remove", type=Path, required=True, help="file of the folders to remove")
    links = verbs.add_parser("links", help="check that every page online keeps its address")
    links.add_argument("built", type=Path)
    args = parser.parse_args()
    if args.verb == "root":
        old = write_root(args.folder, args.version, set(filter(None, args.online.split(","))))
        args.remove.write_text("".join(f"{name}\n" for name in old), encoding="utf-8")
        return 0
    with urllib.request.urlopen(f"{SITE}/main/sitemap.xml", timeout=60) as answer:
        lost = lost_pages(answer.read().decode(), args.built)
    for page in lost:
        print(f"{page} is online and gets lost: add its line to docs/source/redirects.txt")
    return 1 if lost else 0


if __name__ == "__main__":
    sys.exit(main())
