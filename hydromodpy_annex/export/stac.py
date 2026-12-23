"""STAC view of a run: one Item per run, one Collection per campaign of runs.

    hmp export <run> run --format stac    # writes <run>/exports/<run>.json
    collection(runs, folder)              # writes folder/collection.json and one Item per run

The Item is built with pystac, so it carries the STAC version pystac writes (1.1): the
bbox and the footprint in WGS84, taken from the catchment polygon when the run
delineated one and from the extent of the mesh otherwise; the start and end datetimes
of the simulated period; the projection extension for the CRS of the mesh; one asset
per file of the run with its media type, its role and the sha256 of the seal when the
run completed; and a link to the licence of the study when it declares one. Every href
is relative to the item file, so no path of the machine is written.
"""

from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

from hydromodpy.io import atomic_write_text, canonical_json
from hydromodpy.runs.folder import sealed
from hydromodpy.runs.formats import Format, WriteContext, path_of
from hydromodpy.runs.publish import media_type
from hydromodpy.runs.run import Run
from hydromodpy.runs.zarr_store import Study

if TYPE_CHECKING:
    import pystac

    from hydromodpy.grid import Grid

WGS84 = "EPSG:4326"
"""The CRS of a STAC bbox and geometry."""

ZARR_MEDIA_TYPE = "application/vnd.zarr"
"""The media type of the field store, a directory of Zarr arrays."""

LICENSE_IDS = {
    "https://creativecommons.org/licenses/by/4.0/": "CC-BY-4.0",
    "https://creativecommons.org/licenses/by-sa/4.0/": "CC-BY-SA-4.0",
    "https://creativecommons.org/publicdomain/zero/1.0/": "CC0-1.0",
    "https://spdx.org/licenses/MIT": "MIT",
    "https://spdx.org/licenses/Apache-2.0": "Apache-2.0",
    "https://spdx.org/licenses/Etalab-2.0": "etalab-2.0",
}
"""Licence URLs the French studies use, as the SPDX id STAC asks for in `license`."""


def study_of(run: Run) -> Study:
    """The [study] section of the project the run played, empty when it declares none."""
    return Study.model_validate(run.config().get("study") or {})


def license_id(study: Study) -> str:
    """The SPDX id of the licence of the study, `proprietary` when it declares none."""
    url = study.license
    if url is None:
        return "proprietary"
    if url in LICENSE_IDS:
        return LICENSE_IDS[url]
    return url if not url.startswith(("http://", "https://")) else "other"


def seal_of(run: Run) -> dict[str, dict]:
    """`relpath -> {sha256, bytes}` of the sealed entries of a run, a folder combined from
    its arrays the way the seal does; empty when the run never completed."""
    if not sealed(run.path):
        return {}
    content = run.manifest().get("content", {})
    out = dict(content)
    for top in sorted({name.split("/")[0] for name in content if "/" in name}):
        members = sorted(n for n in content if n.startswith(f"{top}/"))
        digest = hashlib.sha256()
        for name in members:
            digest.update(f"{name} {content[name]['sha256']}\n".encode())
        out[top] = {
            "sha256": digest.hexdigest(),
            "bytes": sum(content[name]["bytes"] for name in members),
        }
    return out


def _to_wgs84(crs: Any, geometry: Any) -> Any:
    """A shapely geometry in `crs` (an epsg code or a CRS text) as the same in WGS84."""
    from pyproj import Transformer
    from shapely.ops import transform

    code = f"EPSG:{crs}" if isinstance(crs, int) else str(crs)
    project = Transformer.from_crs(code, WGS84, always_xy=True).transform
    return transform(project, geometry)


def _footprint(run: Run, grid: Grid) -> tuple[dict | None, list[float] | None]:
    """The footprint of the run in WGS84, as (GeoJSON geometry, bbox): the catchment
    polygon when the run delineated one, else the rectangle of the mesh extent, a union
    of the cells costing much on a large mesh for the same bbox. A synthetic site is nowhere."""
    import shapely
    from shapely.geometry import box, mapping

    if "synthetic" in run.config().get("site", {}):
        return None, None
    if "catchment" in run.tables():
        layer = run.table("catchment")
        shape, crs = shapely.union_all(layer.geometry), layer.crs
    else:
        xy = np.asarray(grid.vertices, dtype=float)[:, :2]
        shape = box(xy[:, 0].min(), xy[:, 1].min(), xy[:, 0].max(), xy[:, 1].max())
        crs = grid.crs
    wgs84 = _to_wgs84(crs, shape)
    return mapping(wgs84), list(wgs84.bounds)


def _iso(stamp: np.datetime64) -> str:
    """A datetime64[s] as ISO 8601 UTC, the form STAC asks for."""
    return datetime.fromtimestamp(int(stamp.astype("int64")), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _dates_of(run: Run) -> dict[str, str | None]:
    """The simulated period, ISO 8601 UTC. A run without dates has the instant it was solved."""
    data = run.dataset()
    if not int(data.attrs.get("dated", 1)):
        solved = datetime.fromisoformat(run.outcome()["started_at"]).astimezone(UTC)
        return {"datetime": solved.strftime("%Y-%m-%dT%H:%M:%SZ")}
    bounds = np.asarray(data["time_bounds"].values).astype("datetime64[s]")
    return {
        "datetime": None,  # a period has a start and an end in place of it
        "start_datetime": _iso(bounds[0, 0]),
        "end_datetime": _iso(bounds[-1, 1]),
    }


def _assets_of(run: Run, item_path: Path) -> dict[str, Any]:
    """One STAC asset per file of the run, its href relative to the folder of the item."""
    import pystac
    from pystac.extensions.file import FileExtension

    seal = seal_of(run)
    root = run.path
    here = item_path.resolve().parent

    def asset(target: Path, media: str | None, roles: list[str]) -> Any:
        made = pystac.Asset(
            href=target.resolve().relative_to(here, walk_up=True).as_posix(),
            media_type=media,
            roles=roles,
        )
        info = seal.get(target.relative_to(root).as_posix())
        if info is not None:
            ext = FileExtension.ext(made)
            ext.checksum = "1220" + info["sha256"]  # a multihash: sha2-256 is 0x12 0x20
            ext.size = info["bytes"]
        return made

    assets = {
        "fields.zarr": asset(root / "fields.zarr", ZARR_MEDIA_TYPE, ["data"]),
        "exports": asset(root / "exports", None, ["data"]),
        "config.toml": asset(root / "config.toml", media_type("config.toml"), ["metadata"]),
        "manifest.json": asset(root / "manifest.json", media_type("manifest.json"), ["metadata"]),
    }
    assets[
        "fields.zarr"
    ].description = "The checksum is the sha256 of the lines `<array> <sha256>` of manifest.json."
    for name in run.tables():
        assets[name] = asset(
            root / "tables" / f"{name}.parquet", media_type(f"{name}.parquet"), ["data"]
        )
    return assets


def item_of(run: Run, item_path: Path) -> pystac.Item:
    """The STAC Item of a run, with its asset hrefs relative to `item_path`."""
    import pystac
    from pystac.extensions.projection import ProjectionExtension

    grid = run.grid()
    geometry, bbox = _footprint(run, grid)
    study = study_of(run)
    properties: dict[str, Any] = {
        **_dates_of(run),
        "title": study.title or run.name,
        "description": study.objective or f"HydroModPy run {run.name}",
        "license": license_id(study),
        "hydromodpy:run": run.name,
        "hydromodpy:runId": run.run_id,
    }
    if study.doi:
        properties["doi"] = study.doi
    instant = properties["datetime"]
    item = pystac.Item(
        id=run.run_id,
        geometry=geometry,
        bbox=bbox,
        datetime=instant and datetime.fromisoformat(instant),
        properties=properties,
    )
    if geometry is not None:
        ProjectionExtension.add_to(item)
        proj = ProjectionExtension.ext(item)
        if isinstance(grid.crs, int):
            proj.epsg = grid.crs
        elif grid.crs:
            proj.code = str(grid.crs)
        crs_attrs = run.dataset()["crs"].attrs if "crs" in run.dataset() else {}
        if crs_attrs.get("crs_wkt"):
            proj.wkt2 = str(crs_attrs["crs_wkt"])
    for key, made in _assets_of(run, item_path).items():
        item.add_asset(key, made)
    if study.license and study.license.startswith(("http://", "https://")):
        item.add_link(pystac.Link(rel="license", target=study.license, media_type="text/html"))
    return item


def _write_payload(payload: dict, path: Path) -> Path:
    """Write a STAC object as canonical JSON, its self link as its file name only:
    pystac would resolve a relative self href to the absolute path of the machine."""
    links = payload.get("links")
    if links is not None:
        payload["links"] = [
            {"rel": "self", "href": path.name, "type": "application/json"},
            *[link for link in links if link["rel"] != "self"],
        ]
    return atomic_write_text(path, canonical_json(payload, indent=2) + "\n")


def write_stac(ctx: WriteContext) -> list[Path]:
    """Write the STAC Item of the run at the place of the request."""
    out = path_of(ctx)
    return [_write_payload(item_of(ctx.run, out).to_dict(), out)]


def _collection_id(runs: list[Run]) -> str:
    """The id of a collection of runs: the chain they share, else the project folder."""
    ids = {(run.provenance().get("chain") or {}).get("id") for run in runs} - {None}
    if len(ids) == 1:
        return ids.pop()
    return runs[0].path.parent.parent.name


def collection(runs: list[Run], folder: Path) -> list[Path]:
    """Write a STAC Collection of several runs (a campaign) into `folder`:
    `collection.json` and one Item per run named by its run id. A Collection already
    gathers what a Catalog would, so no catalog is written beside it."""
    import pystac

    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    cid = _collection_id(runs)
    study = study_of(runs[0])
    boxes, starts, ends, solved, written = [], [], [], [], []
    for run in runs:
        path = folder / f"{run.run_id}.json"
        item = item_of(run, path)
        item.add_link(pystac.Link(rel="collection", target="collection.json"))
        payload = item.to_dict()
        payload["collection"] = cid
        _write_payload(payload, path)
        written.append(path)
        boxes += [item.bbox] if item.bbox else []
        solved += [item.datetime] if item.datetime else []
        starts += [item.common_metadata.start_datetime] if not item.datetime else []
        ends += [item.common_metadata.end_datetime] if not item.datetime else []
    # STAC wants an extent: the one of the runs that have a place and a period, else the whole world
    # and the days of the solves
    boxes = boxes or [[-180.0, -90.0, 180.0, 90.0]]
    starts, ends = starts or solved, ends or solved
    extent = pystac.Extent(
        spatial=pystac.SpatialExtent(
            bboxes=[
                [
                    min(b[0] for b in boxes),
                    min(b[1] for b in boxes),
                    max(b[2] for b in boxes),
                    max(b[3] for b in boxes),
                ]
            ]
        ),
        temporal=pystac.TemporalExtent(intervals=[[min(starts), max(ends)]]),
    )
    coll = pystac.Collection(
        id=cid,
        description=study.objective or f"HydroModPy runs of {runs[0].path.parent.parent.name}",
        extent=extent,
        license=license_id(study),
        title=study.title or cid,
    )
    for path in written:
        coll.add_link(pystac.Link(rel="item", target=path.name))
    out = folder / "collection.json"
    _write_payload(coll.to_dict(), out)
    return [out, *written]


STAC = Format(
    ".json",
    ("run",),
    "many",
    (),
    False,
    write_stac,
    'The STAC Item of the run itself, for `variable = "run"`.',
)
"""The STAC format, served by the entry point `stac` of `hydromodpy.export.format`."""
