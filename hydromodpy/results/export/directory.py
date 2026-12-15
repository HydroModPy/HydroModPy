"""FAIR views of a sealed run directory, read from the directory alone.

:func:`context_from_directory` is the only way a view gets its
:class:`FairExportContext`: from the seal and the documents beside it, never
from a workspace, the index or a ``sim_id``. A run directory handed
to somebody else carries none of those. The views are written into that
directory.

Three rules, each one a way a view could say more than the directory.

**A view renders the seal and nothing else.** It reads ``manifest.json`` and
``provenance.json``.
It never hashes an artifact again, never opens a workspace file and never
reads the clock: it is dated by ``sealed_at``. Rendering it twice gives the
same bytes, so a view can be deleted and written again at any time.

**Every href is relative to the directory.** The crate root ``./`` of the
RO-Crate is the directory that holds ``ro-crate-metadata.json``, and the STAC
assets resolve against ``stac-item.json``. A view written anywhere else names
paths that resolve nowhere.

**Nothing is claimed that the directory does not say.** The licence and the
creators of a run come from the ``[publication]`` table of its frozen
``config.toml``; a run without one says ``LicenseRef-undetermined`` rather
than a default. A bounding box is written in WGS84, as STAC and schema.org require,
and only when the directory names the CRS of the box it records.
"""

from __future__ import annotations

import json
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from hydromodpy.core.exceptions import ExportError
from hydromodpy.core.io.file_digest import sha256_and_size
from hydromodpy.results.export.context import AssetEntry, FairExportContext, InputEntry
from hydromodpy.results.publication import PublicationConfig
from hydromodpy.results.record.manifest import read_manifest
from hydromodpy.results.record.record import PROVENANCE_VERSIONS
from hydromodpy.results.storage.contract import (
    RUN_CONFIG_FILENAME,
    RUN_MANIFEST_FILENAME,
    RUN_PROVENANCE_FILENAME,
)
from hydromodpy.results.storage.json_io import read_sealed_json
from hydromodpy.schema.media_types import (
    JSON_MEDIA_TYPE,
    OCTET_STREAM_MEDIA_TYPE,
    PARQUET_MEDIA_TYPE,
    TOML_MEDIA_TYPE,
    ZARR_MEDIA_TYPE,
)
from hydromodpy.schema.sources import UNDETERMINED

_RUN_FORMAT_MEDIA_TYPES: dict[str, str] = {
    "json": JSON_MEDIA_TYPE,
    "toml": TOML_MEDIA_TYPE,
    "zarr": ZARR_MEDIA_TYPE,
    "parquet": PARQUET_MEDIA_TYPE,
}
"""The ``format`` labels of a run manifest that name a type the table holds.

Any other label is written as an octet stream:
the run manifest records a suffix, not a type, and a view does not guess one.
"""

_DIRECTORY_FORMATS: frozenset[str] = frozenset({"zarr", "directory"})
"""The ``format`` labels of a run manifest that name a directory, not a file."""

_LICENCE_URLS: dict[str, str] = {
    "cc-by-4.0": "https://creativecommons.org/licenses/by/4.0/",
    "cc-by-sa-4.0": "https://creativecommons.org/licenses/by-sa/4.0/",
    "cc0-1.0": "https://creativecommons.org/publicdomain/zero/1.0/",
    "etalab-2.0": "https://spdx.org/licenses/etalab-2.0",
}
"""SPDX ids the exporters already know by URL. Any other id is kept as it is."""

_WGS84_EPSG = 4326


def context_from_directory(directory: Path | str) -> FairExportContext:
    """Build the export context of a sealed run directory.

    A run manifest carries ``manifest_version``. An unsealed
    directory is refused, because a view renders the seal and there is none.
    """
    root = Path(directory)
    manifest_path = root / RUN_MANIFEST_FILENAME
    if not manifest_path.is_file():
        raise ExportError(
            f"{root} carries no {RUN_MANIFEST_FILENAME}: it is not sealed, "
            "and a generated view renders the seal"
        )
    manifest = _read_object(manifest_path)
    if manifest.get("profile") == "run" or "manifest_version" in manifest:
        return _run_context(root, read_manifest(root))
    raise ExportError(f"{manifest_path} is not a run manifest; no view can be rendered from it")


def sealed_root_of(path: Path | str) -> Path:
    """Return the sealed directory a view renders, for a path inside or equal to one.

    A whole-run format writes either in the sealed directory itself, where
    its relative paths resolve, or at one path under it, an export the run
    asked for. Either way the view renders the same seal, and this returns
    the directory that carries it.

    Raises
    ------
    ExportError
        When no directory from *path* upwards carries ``manifest.json``.
    """
    here = Path(path)
    here = here if here.is_dir() else here.parent
    while not (here / RUN_MANIFEST_FILENAME).is_file():
        if here.parent == here:
            raise ExportError(
                f"no sealed directory carries {path!r}: a generated view renders the seal, "
                "and none is reachable from there."
            )
        here = here.parent
    return here


# ---------------------------------------------------------------------------
# run profile
# ---------------------------------------------------------------------------


def _run_context(root: Path, manifest: Mapping[str, Any]) -> FairExportContext:
    """Read a run directory: its seal, and the provenance the seal hashes."""
    run = _mapping(manifest.get("run"))
    geometry = _mapping(manifest.get("geometry"))
    period = _mapping(manifest.get("period"))
    provenance_path = root / RUN_PROVENANCE_FILENAME
    provenance: Mapping[str, Any] = (
        read_sealed_json(provenance_path, PROVENANCE_VERSIONS, key="provenance_version")
        if provenance_path.is_file()
        else {}
    )
    solver = _mapping(provenance.get("solver"))
    git = _mapping(provenance.get("git"))
    environment = _mapping(provenance.get("environment"))

    identity = _mapping(manifest.get("identity"))
    replay = _mapping(_mapping(manifest.get("lineage")).get("replay"))
    epsg = _int_or_none(geometry.get("crs_epsg"))
    crs_wkt = geometry.get("crs_wkt")
    sim_row: dict[str, Any] = {
        "name": run.get("name"),
        "description": run.get("description"),
        "project": run.get("project"),
        "n_cells": geometry.get("n_cells"),
        "n_layers": geometry.get("n_layers"),
        "n_timesteps": period.get("n_timesteps"),
        "crs_epsg": epsg,
        # 72 of 78 real manifests hold an EPSG code in this field, not WKT.
        "crs_wkt": crs_wkt if _is_wkt(crs_wkt) else None,
        "doi": run.get("doi"),
        "contact_email": run.get("contact_email"),
        "started_at": run.get("started_at"),
        "ended_at": run.get("ended_at"),
        "period_start": period.get("start"),
        "period_end": period.get("end"),
        "request_id": identity.get("request_id"),
        "solution_key": identity.get("solution_key"),
        "replay_class": replay.get("class"),
        **_bbox_columns(_wgs84_bbox(geometry.get("bbox"), epsg)),
    }
    sim_id = str(run.get("sim_id") or root.name)
    publication = publication_of(root)
    return FairExportContext(
        sim_id=sim_id,
        sim_row=sim_row,
        runs_env={
            "git_commit": git.get("commit"),
            "rng_seed": environment.get("rng_seed"),
        },
        workspace_meta={},
        workspace_path=root,
        license_url=(
            _licence_reference(publication.license) if publication.license else UNDETERMINED.spdx
        ),
        creator_name=", ".join(publication.creators) or None,
        creator_email=_text_or_none(run.get("contact_email")),
        assets=(_seal_asset(root), *_run_assets(manifest.get("artifacts"))),
        inputs=tuple(_run_inputs(manifest.get("inputs"))),
        lockfile_path=None,
        solver_binary_sha256=_text_or_none(solver.get("binary_sha256")),
        solver_name=_text_or_none(solver.get("name")),
        solver_version=_text_or_none(solver.get("version")),
        hydromodpy_version=str(_mapping(provenance.get("tool")).get("version") or "unknown"),
        generated_at=str(manifest.get("sealed_at") or ""),
    )


def publication_of(root: Path) -> PublicationConfig:
    """Return the ``[publication]`` table of the frozen ``config.toml`` of a run directory.

    An empty table when the directory has no frozen config or the config
    declares none.
    """
    config = root / RUN_CONFIG_FILENAME
    if not config.is_file():
        return PublicationConfig()
    with config.open("rb") as handle:
        table = tomllib.load(handle).get("publication") or {}
    return PublicationConfig.model_validate(table)


def _run_assets(entries: Any) -> list[AssetEntry]:
    """Turn the artifact list of a run seal into assets, the seal itself aside."""
    assets: list[AssetEntry] = []
    for entry in _records(entries):
        path = str(entry.get("path") or "")
        if not path or path == RUN_MANIFEST_FILENAME:
            continue
        role = str(entry.get("role") or "other")
        file_format = str(entry.get("format") or "")
        assets.append(
            AssetEntry(
                key=path,
                relative_path=path,
                media_type=_RUN_FORMAT_MEDIA_TYPES.get(file_format, OCTET_STREAM_MEDIA_TYPE),
                roles=(_stac_role(role), role),
                # The digest of a directory store is not the digest of a file.
                sha256=None
                if file_format in _DIRECTORY_FORMATS
                else _text_or_none(entry.get("sha256")),
                size_bytes=_int_or_none(entry.get("bytes")),
            )
        )
    return assets


def _run_inputs(entries: Any) -> list[InputEntry]:
    """Turn the input list of a run seal into input entries.

    Only the file name of a recorded path reaches a view: the seal stores the
    absolute path the run read, which names the account that ran it.
    """
    return [
        InputEntry(
            role=str(entry.get("role") or "input"),
            category=str(entry.get("category") or ""),
            original_path=Path(str(entry.get("path") or "")).name,
            sha256=str(entry.get("sha256") or ""),
            size_bytes=_int_or_none(entry.get("bytes")) or 0,
        )
        for entry in _records(entries)
    ]


def _stac_role(role: str) -> str:
    """Map a run artifact role onto the STAC asset role vocabulary."""
    if role in ("fields", "data") or role.startswith("table:"):
        return "data"
    return "metadata"


def _licence_reference(expression: str) -> str:
    """Return the URL the exporters use for a known SPDX id, else the id."""
    return _LICENCE_URLS.get(expression.strip().lower(), expression)


# ---------------------------------------------------------------------------
# shared readers
# ---------------------------------------------------------------------------


def _seal_asset(root: Path) -> AssetEntry:
    """Name the seal as an asset, hashed from its bytes.

    A seal cannot record its own digest. The view records it, which ties the
    view to the one seal it was rendered from.
    """
    digest, size = sha256_and_size(root / RUN_MANIFEST_FILENAME)
    return AssetEntry(
        key=RUN_MANIFEST_FILENAME,
        relative_path=RUN_MANIFEST_FILENAME,
        media_type=JSON_MEDIA_TYPE,
        roles=("metadata", "manifest"),
        sha256=digest,
        size_bytes=size,
        description="Seal of this directory, written last.",
    )


def _wgs84_bbox(bbox: Any, epsg: int | None) -> tuple[float, float, float, float] | None:
    """Reproject a native bounding box to WGS84 longitude and latitude.

    A box whose CRS is not named is dropped rather than written as if it were
    in degrees: a synthetic model in meters would land in the Gulf of Guinea.
    """
    native = _bbox_or_none(bbox)
    if native is None or epsg is None:
        return None
    if epsg == _WGS84_EPSG:
        return native
    from pyproj import Transformer
    from pyproj.exceptions import CRSError

    try:
        transformer = Transformer.from_crs(epsg, _WGS84_EPSG, always_xy=True)
    except CRSError:
        return None
    xmin, ymin, xmax, ymax = transformer.transform_bounds(*native)
    return (float(xmin), float(ymin), float(xmax), float(ymax))


def _bbox_columns(bbox: tuple[float, float, float, float] | None) -> dict[str, float]:
    """Spell a box the way :attr:`FairExportContext.bbox` reads it."""
    if bbox is None:
        return {}
    keys = ("bbox_xmin", "bbox_ymin", "bbox_xmax", "bbox_ymax")
    return dict(zip(keys, bbox, strict=True))


def _bbox_or_none(value: Any) -> tuple[float, float, float, float] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        xmin, ymin, xmax, ymax = (float(v) for v in value)
    except (TypeError, ValueError):
        return None
    return (xmin, ymin, xmax, ymax)


def _is_wkt(value: Any) -> bool:
    return isinstance(value, str) and "[" in value


def _int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _text_or_none(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text or None


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _records(value: Any) -> list[Mapping[str, Any]]:
    if not isinstance(value, list):
        return []
    return [entry for entry in value if isinstance(entry, Mapping)]


def _read_object(path: Path) -> Mapping[str, Any]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ExportError(f"{path} cannot be read as JSON: {exc}") from exc
    if not isinstance(document, Mapping):
        raise ExportError(f"{path} is not a JSON object")
    return document


__all__ = [
    "context_from_directory",
    "publication_of",
    "sealed_root_of",
]
