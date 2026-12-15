"""Writing the STAC, PROV and RO-Crate views inside a sealed run directory.

The seal stays intact, and an extent in a bbox (metres in the CRS of the data) is
reprojected to WGS84 degrees.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

from hydromodpy.core.exceptions import ExportError, SchemaVersionMismatchError
from hydromodpy.core.io.file_digest import sha256_and_size
from hydromodpy.results.export.context import FairExportContext
from hydromodpy.results.export.directory import context_from_directory
from hydromodpy.results.export.rocrate import write_ro_crate_view
from hydromodpy.results.record.manifest import list_artifacts
from hydromodpy.results.record.record import PROVENANCE_VERSION
from hydromodpy.results.storage.contract import ALLOWED_RUN_ENTRIES
from hydromodpy.results.zarr_store.constants import ZARR_SCHEMA_VERSION
from hydromodpy.schema.generated_views import (
    GENERATED_VIEWS,
    RO_CRATE_VIEW_FILENAME,
    STAC_ITEM_VIEW_FILENAME,
)
from hydromodpy.schema.media_types import GEOPACKAGE_MEDIA_TYPE, GEOTIFF_MEDIA_TYPE
from hydromodpy_annex.export.prov import write_prov_view
from hydromodpy_annex.export.stac import write_stac_item_view
from tests._helpers.sealed_runs import manifest_document

pytestmark = pytest.mark.fast

SIM_ID = "4b18da07-43bc-4b02-a7a8-41884e88f39e"
SEALED_AT = "2026-09-11T00:40:16.903833+00:00"
NANCON_BBOX_L93 = [385087.5, 6814387.5, 396862.5, 6827287.5]


def write_views(
    directory: Path | str,
    formats: Iterable[str] = ("rocrate", "stac", "prov"),
) -> tuple[Path, ...]:
    """Write the requested views of a sealed directory inside it."""
    writers = {
        "rocrate": write_ro_crate_view,
        "stac": write_stac_item_view,
        "prov": write_prov_view,
    }
    requested = tuple(dict.fromkeys(formats))
    unknown = [name for name in requested if name not in writers]
    if unknown:
        raise ValueError(
            f"unknown view format(s) {', '.join(unknown)}; expected one of {', '.join(writers)}"
        )
    root = Path(directory)
    context = context_from_directory(root)
    return tuple(writers[name](root, context=context) for name in requested)


def _run_directory(
    root: Path, *, crs_epsg: int | None = 2154, bbox: list[float] | None = None
) -> Path:
    """A sealed run directory, written the way the run seal writes one."""
    run_dir = root / "runs" / "transient_nwt"
    (run_dir / "fields.zarr").mkdir(parents=True)
    (run_dir / "fields.zarr" / "zarr.json").write_text(
        json.dumps({"attributes": {"zarr_schema_version": ZARR_SCHEMA_VERSION}}), encoding="utf-8"
    )
    (run_dir / "tables.parquet").mkdir()
    (run_dir / "tables.parquet" / "mass_balance.parquet").write_bytes(b"PAR1" * 8)
    (run_dir / "config.toml").write_text("[simulation]\n", encoding="utf-8")
    (run_dir / "provenance.json").write_text(
        json.dumps(
            {
                "provenance_version": PROVENANCE_VERSION,
                "sim_id": SIM_ID,
                "tool": {"name": "hydromodpy", "version": "2.0.0a1"},
                "git": {"commit": "c2fd549bd950e321ddbd04505ad9a5cea516ecd0", "dirty": True},
                "platform": {"hostname": "workstation", "user": "someone"},
                "environment": {"rng_seed": 7},
                "solver": {
                    "name": "modflow_nwt",
                    "version": "1.3.0",
                    "binary_sha256": "ab" * 32,
                },
            }
        ),
        encoding="utf-8",
    )
    manifest = manifest_document(
        sim_id=SIM_ID,
        name="transient_nwt",
        sealed_at=SEALED_AT,
        run={
            "project": "02_nancon_watershed",
            "solver": "modflow_nwt",
            "started_at": "2026-09-11T02:40:15+02:00",
            "ended_at": "2026-09-11T02:40:16+02:00",
            "description": "Nancon, transient, MODFLOW-NWT.",
        },
        geometry={
            "n_cells": 27004,
            "n_layers": 1,
            "crs_wkt": "EPSG:2154",
            "crs_epsg": crs_epsg,
            "bbox": NANCON_BBOX_L93 if bbox is None else bbox,
        },
        period={
            "start": "2000-01-01T00:00:00+01:00",
            "end": "2003-01-01T00:00:00+01:00",
            "n_timesteps": 36,
        },
        inputs=[
            {
                "role": "dem",
                "category": "data",
                "declared_path": "DEM_armorican_massif.tif",
                "path": str(root / "private" / "home" / "DEM_armorican_massif.tif"),
                "portable": False,
                "sha256": "e2" * 32,
                "bytes": 94812848,
            }
        ],
        artifacts=list_artifacts(run_dir),
    )
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return run_dir


def _read(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_run_views_stay_outside_the_seal(tmp_path: Path) -> None:
    run_dir = _run_directory(tmp_path)
    write_views(run_dir)
    inventoried = {entry["path"] for entry in list_artifacts(run_dir)}
    assert not inventoried & GENERATED_VIEWS
    assert {entry.name for entry in run_dir.iterdir()} <= ALLOWED_RUN_ENTRIES


def test_extent_is_reprojected_to_wgs84(tmp_path: Path) -> None:
    run_dir = _run_directory(tmp_path)
    write_views(run_dir)
    item = _read(run_dir / STAC_ITEM_VIEW_FILENAME)
    xmin, ymin, xmax, ymax = item["bbox"]
    assert -1.4 < xmin < xmax < -1.0
    assert 48.2 < ymin < ymax < 48.6
    crate = _read(run_dir / RO_CRATE_VIEW_FILENAME)
    boxes = [node["box"] for node in crate["@graph"] if node.get("@type") == "GeoShape"]
    assert boxes == [" ".join(str(v) for v in (ymin, xmin, ymax, xmax))]


def test_unsealed_directory(tmp_path: Path) -> None:
    root = tmp_path / "unsealed"
    root.mkdir()
    with pytest.raises(ExportError, match="not sealed"):
        write_views(root)
    assert not {entry.name for entry in root.iterdir()} & GENERATED_VIEWS


def test_unknown_manifest_profile(tmp_path: Path) -> None:
    (tmp_path / "manifest.json").write_text('{"schema": "other"}', encoding="utf-8")
    with pytest.raises(ExportError, match="is not a run manifest"):
        context_from_directory(tmp_path)
