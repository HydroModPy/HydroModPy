"""A run of ``mode = "prepare"`` delineates, loads and seals, with no mesh and no solver.

One project folder, the 80 x 80 pixel valley at 25 m written by the test under
``inputs/``, and three run requests in JSON, played in order with
``hmp run <request>.json --base .``:

1. An outlet: the run is sealed, its manifest names the solver ``prepare``, its
   ``exports/`` hold the watershed, its contour, the clipped DEM and a copy of the
   DEM it read, and the scratch of the project is empty.
2. A polygon: the watershed is the polygon.
3. A rectangle (``kind = "bbox"``) whose edges fall inside pixels: the domain is
   the rectangle moved out to the pixel edges.

A fourth request adds ``[overview]`` to the outlet: the same run draws the
catchment card, seals its ``data_inventory`` and the window of the card, writes
its panels and its page, and is the card the site's report finds.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.results.record.manifest import is_sealed

DEM_PATH = "inputs/dem.tif"
EXPORTS = [
    {"variable": ["watershed", "watershed_contour", "watershed_dem"]},
    {"variable": "inputs"},
]
CATCHMENTS = {
    "outlet": {
        "kind": "from_outlet_coord",
        "x_outlet": 1012.5,
        "y_outlet": 37.5,
        "snap_dist": "75 m",
        "buff_area": "50 m",
    },
    "polygon": {
        "kind": "from_polyg_shp",
        "polyg_shp_path": "inputs/contour.gpkg",
        "buff_area": "50 m",
    },
    "rectangle": {"kind": "bbox", "xmin": 510.0, "ymin": 490.0, "xmax": 1490.0, "ymax": 1260.0},
}


def _hmp(root: Path, env: dict[str, str], *argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "hydromodpy", *argv],
        cwd=root,
        env=dict(env),
        capture_output=True,
        text=True,
        timeout=600,
    )


def _write_inputs(root: Path) -> None:
    """Write the valley DEM and the contour of the polygon under ``inputs/``."""
    import geopandas as gpd
    import rasterio
    from rasterio.transform import from_origin
    from shapely.geometry import box

    inputs = root / "inputs"
    inputs.mkdir(parents=True, exist_ok=True)
    rows = cols = 80
    yy, xx = np.mgrid[0:rows, 0:cols]
    elev = 100.0 + 0.05 * (rows - 1 - yy) + 0.1 * np.abs(xx - 40.0)
    with rasterio.open(
        inputs / "dem.tif",
        "w",
        driver="GTiff",
        height=rows,
        width=cols,
        count=1,
        dtype="float64",
        crs="EPSG:2154",
        nodata=-9999.0,
        transform=from_origin(0.0, 2000.0, 25.0, 25.0),
    ) as dst:
        dst.write(elev, 1)
    contour = box(500.0, 500.0, 1500.0, 1500.0)
    gpd.GeoDataFrame(geometry=[contour], crs="EPSG:2154").to_file(inputs / "contour.gpkg")


def _request(name: str, **more: object) -> str:
    config = {
        "workflow": {"mode": "prepare"},
        "site": {"name": name},
        "geographic": {"dem_correc_type": "fill", "catchment": CATCHMENTS[name]},
        "data": {"types": ["dem"], "dem": {"sources": [{"source": "file", "path": DEM_PATH}]}},
        "export": EXPORTS,
        **more,
    }
    return json.dumps({"schema": "hydromodpy.request.v1", "config": config}, indent=1)


def _area_km2(path: Path) -> float:
    import geopandas as gpd

    return float(gpd.read_file(path).area.sum()) / 1e6


@pytest.mark.timeout(300)
def test_a_run_prepares_its_domain(tmp_path: Path, scenario_env: dict[str, str]) -> None:
    root = tmp_path / "valley"
    root.mkdir()
    (root / "project.toml").write_text("[workspace]\n", encoding="utf-8")
    _write_inputs(root)

    areas = {}
    for name in CATCHMENTS:
        (root / f"{name}.json").write_text(_request(name), encoding="utf-8")
        result = _hmp(root, scenario_env, "run", f"{name}.json", "--base", ".")
        assert result.returncode == 0, result.stdout + result.stderr
        run = root / "runs" / name
        assert is_sealed(run)
        manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["run"]["solver"] == "prepare"
        exports = run / "exports"
        for layer in ("watershed.gpkg", "watershed_contour.gpkg", "watershed_dem.tif"):
            assert (exports / layer).is_file(), f"{name}: {layer} missing"
        assert (exports / "inputs" / "dem.tif").read_bytes() == (root / DEM_PATH).read_bytes()
        areas[name] = _area_km2(exports / "watershed.gpkg")

    scratch = root / ".hmp" / "scratch"
    assert not scratch.exists() or not any(scratch.iterdir())
    assert areas["outlet"] > 0.0
    assert areas["polygon"] == pytest.approx(1.0, rel=1e-6)
    # 500..1500 by 475..1275 m once the edges move out to the 25 m pixels.
    assert areas["rectangle"] == pytest.approx(1.0 * 0.8, rel=1e-6)


@pytest.mark.timeout(300)
def test_a_prepare_run_draws_the_card(tmp_path: Path, scenario_env: dict[str, str]) -> None:
    import pandas as pd

    from hydromodpy.display.overview.location import card_run_dir

    root = tmp_path / "valley"
    root.mkdir()
    (root / "project.toml").write_text("[workspace]\n", encoding="utf-8")
    _write_inputs(root)
    card = {"name": "valley", "date_start": "2020-01-01", "date_end": "2020-12-31"}
    (root / "card.json").write_text(_request("outlet", overview=card), encoding="utf-8")

    result = _hmp(root, scenario_env, "run", "card.json", "--base", ".")

    assert result.returncode == 0, result.stdout + result.stderr
    run = root / "runs" / "card"
    manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["run"]["solver"] == "prepare"
    period = manifest["period"]
    assert (period["start"], period["end"]) == ("2020-01-01T00:00:00Z", "2020-12-31T00:00:00Z")
    inventory = pd.read_parquet(run / "tables.parquet" / "data_inventory.parquet")
    assert inventory[["row_kind", "family", "records"]].to_dict("records") == [
        {"row_kind": "family", "family": "dem", "records": 1}
    ]
    assert (run / "figures" / "map_dem.png").is_file()
    assert (run / "figures" / "stats_card.png").is_file()
    assert (run / "report" / "index.html").is_file()
    assert card_run_dir(root, "outlet") == run
