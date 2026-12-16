"""The three minimal requests of ``mode = "prepare"``: an outlet, a polygon and a rectangle.

They are the contract a portal writes to get a domain and its inputs without a
solve, so their text is frozen here. A change of the grammar that refuses one
of them breaks this test before it breaks a portal.
"""

from __future__ import annotations

from pathlib import Path

import geopandas as gpd
import pytest
from shapely.geometry import box

from hydromodpy.config.loading import load
from hydromodpy.project.api import check
from hydromodpy.project.request import read_request, workflow_of
from hydromodpy.workflow.steps.sequence import prepare_steps

EXPORTS = (
    '[{"variable": ["watershed", "watershed_contour", "watershed_dem"]}, {"variable": "inputs"}]'
)

DEM = '"data": {"types": ["dem"], "dem": {"sources": [{"source": "bdalti"}]}}'

REQUESTS: dict[str, str] = {
    "from_outlet_coord": (
        '{"schema": "hydromodpy.request.v1", "config": {'
        '"workflow": {"mode": "prepare"}, "site": {"name": "outlet"}, '
        '"geographic": {"crs_project": "EPSG:2154", "dem_correc_type": "fill", "catchment": {'
        '"kind": "from_outlet_coord", "x_outlet": 141769.0, "y_outlet": 6849539.0, '
        '"snap_dist": "100 m", "buff_area": "10% of sqrt(area)"}}, '
        f'{DEM}, "export": {EXPORTS}}}}}'
    ),
    "from_polyg_shp": (
        '{"schema": "hydromodpy.request.v1", "config": {'
        '"workflow": {"mode": "prepare"}, "site": {"name": "polygon"}, '
        '"geographic": {"crs_project": "EPSG:2154", "dem_correc_type": "fill", "catchment": {'
        '"kind": "from_polyg_shp", "polyg_shp_path": "contour.gpkg", '
        '"buff_area": "10% of sqrt(area)"}}, '
        f'{DEM}, "export": {EXPORTS}}}}}'
    ),
    "bbox": (
        '{"schema": "hydromodpy.request.v1", "config": {'
        '"workflow": {"mode": "prepare"}, "site": {"name": "rectangle"}, '
        '"geographic": {"crs_project": "EPSG:2154", "dem_correc_type": "fill", "catchment": {'
        '"kind": "bbox", "xmin": 138000.0, "ymin": 6844000.0, '
        '"xmax": 146000.0, "ymax": 6851000.0}}, '
        f'{DEM}, "export": {EXPORTS}}}}}'
    ),
}


@pytest.mark.parametrize("kind", sorted(REQUESTS))
def test_a_minimal_request_reads_as_a_prepare_run(kind: str, tmp_path: Path) -> None:
    (tmp_path / "project.toml").write_text("[workspace]\n", encoding="utf-8")
    contour = box(140000.0, 6845000.0, 143000.0, 6849000.0)
    gpd.GeoDataFrame(geometry=[contour], crs="EPSG:2154").to_file(tmp_path / "contour.gpkg")
    path = tmp_path / f"{kind}.json"
    path.write_text(REQUESTS[kind], encoding="utf-8")

    request = read_request(path)
    cfg = load(request.config, base=tmp_path)
    found = check(path, partial=False)

    assert workflow_of(request) == "prepare"
    assert cfg.workflow.mode == "prepare"
    assert cfg.geographic.catch_def == kind
    assert [list(block.names) for block in cfg.export] == [
        ["watershed", "watershed_contour", "watershed_dem"],
        ["inputs"],
    ]
    assert [item for item in found if item.severity == "error"] == []


def test_check_reads_a_request_as_run_reads_it(tmp_path: Path) -> None:
    (tmp_path / "project.toml").write_text("[workspace]\n", encoding="utf-8")
    path = tmp_path / "rectangle.json"
    path.write_text(REQUESTS["bbox"].replace('"xmin": 138000.0, ', ""), encoding="utf-8")

    found = check(path, partial=False)

    assert [(item.path, item.severity) for item in found if item.severity == "error"] == [
        ("geographic.catchment.bbox.xmin", "error")
    ]


def test_a_prepare_run_stops_after_the_data() -> None:
    assert [step.name for step in prepare_steps()] == [
        "validate",
        "resolve",
        "build_geographic",
        "load_data",
        "prepare_solver",
        "overview",
        "export",
        "seal",
    ]
