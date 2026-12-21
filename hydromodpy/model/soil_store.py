"""Stored soil product: the ``soil.npz`` / ``soil.json`` layout of a run folder (products/soil).

``write_soil`` persists a ``SoilProduct`` as uncompressed arrays; ``read_soil`` rebuilds it from
the run's options. The array names are the run-folder contract: ``fluxes_<field>`` for each
``SoilFluxes`` array, ``end_<field>`` for the final ``SoilState``, ``columns_<field>`` for each
``SoilColumns`` array, plus the gridded outputs and metadata.
"""

from __future__ import annotations

import json
import zipfile
from dataclasses import fields
from pathlib import Path

import numpy as np

from hydromodpy.errors import DataError
from hydromodpy.model.soil import SoilFluxes, SoilProduct, SoilState, soil_parameters
from hydromodpy.model.soil_columns import SOILMAPS, SoilColumns
from hydromodpy.model.soil_options import SoilOptions

# The stored names come from the dataclasses, so the layout cannot drift from them.
_FLUX_KEYS = tuple(
    f.name
    for f in fields(SoilFluxes)
    if not f.name.endswith("_start") and f.name not in ("end", "runoff_quick")
)
_START_KEYS = tuple(f.name for f in fields(SoilFluxes) if f.name.endswith("_start"))
_COL_KEYS = ("cell_index", "class_index", "x", "y", "ru_shape", "cell_fraction", "basin_weight")
_END_KEYS = ("soil_mm", "transit_mm", "cn_storage_mm", "snow_mm")


def write_soil(product: SoilProduct, directory: Path) -> None:
    """Persist ``product`` to ``directory`` as uncompressed ``soil.npz`` and ``soil.json``."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    fluxes, cols = product.fluxes, product.columns
    arrays: dict[str, np.ndarray] = {
        "days": product.days,
        "precipitation": product.precipitation,
        "etp": product.etp,
        "recharge_grid": product.recharge,
        "residual_etp_grid": product.residual_etp,
        "runoff_grid": product.runoff,
        "x": product.x,
        "y": product.y,
        "ru_mm": product.parameters.ru_mm,
        **{f"fluxes_{k}": getattr(fluxes, k) for k in _FLUX_KEYS + _START_KEYS},
        **{f"end_{k}": getattr(fluxes.end, k) for k in _END_KEYS},
        **{f"columns_{k}": getattr(cols, k) for k in _COL_KEYS},
    }
    for k, v in (
        ("temperature", product.temperature),
        ("kc_by_day", product.kc_by_day),
        ("fluxes_runoff_quick", fluxes.runoff_quick),
        *((f"columns_{n}", getattr(cols, n)) for n in SOILMAPS),
    ):
        if v is not None:
            arrays[k] = v
    np.savez(directory / "soil.npz", **arrays)
    meta = {
        "spinup_cycles": product.spinup_cycles,
        "never_full_columns": product.never_full_columns,
        "crs": product.crs,
        "raster_mean_mm": cols.raster_mean_mm,
    }
    (directory / "soil.json").write_text(json.dumps(meta), encoding="utf-8")


def read_soil(directory: Path, options: SoilOptions) -> SoilProduct:
    """Reload a stored ``SoilProduct`` from ``directory`` using the run's ``options``."""
    directory = Path(directory)
    try:
        with np.load(directory / "soil.npz") as stored:
            a = {k: stored[k] for k in stored.files}
        meta = json.loads((directory / "soil.json").read_text(encoding="utf-8"))
        cols = SoilColumns(
            **{k: a[f"columns_{k}"] for k in _COL_KEYS},
            raster_mean_mm=meta["raster_mean_mm"],
            **{n: a.get(f"columns_{n}") for n in SOILMAPS},
        )
        fluxes = SoilFluxes(
            **{k: a[f"fluxes_{k}"] for k in _FLUX_KEYS + _START_KEYS},
            end=SoilState(**{k: a[f"end_{k}"] for k in _END_KEYS}),
            runoff_quick=a.get("fluxes_runoff_quick"),
        )
        return SoilProduct(
            recharge=a["recharge_grid"],
            residual_etp=a["residual_etp_grid"],
            runoff=a["runoff_grid"],
            days=a["days"],
            x=a["x"],
            y=a["y"],
            precipitation=a["precipitation"],
            etp=a["etp"],
            fluxes=fluxes,
            columns=cols,
            options=options,
            parameters=soil_parameters(options, a["ru_mm"], cols),
            spinup_cycles=meta["spinup_cycles"],
            never_full_columns=meta["never_full_columns"],
            crs=meta["crs"],
            temperature=a.get("temperature"),
            kc_by_day=a.get("kc_by_day"),
        )
    except (OSError, KeyError, EOFError, zipfile.BadZipFile) as exc:
        raise DataError(
            f"stored soil product in {directory} is unreadable ({exc!r}), delete it", code="E203"
        ) from exc
