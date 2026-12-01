"""``catchment-delineate`` invoked the way an orchestrator invokes it, one directory in, one seal out.

The terrain is a synthetic grid of 30 x 30 cells of 25 m with two valleys that drain south, along
columns 7 and 22, and a ridge between them. The outlet sits in the western valley one row above the
southern edge, so the catchment is the 15 western columns, 450 cells, and the snap moves the outlet
one cell south onto the edge. The directory is read the way a stranger would, with ``rasterio``,
``geopandas`` and ``json``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.catchment.algorithms.catchment_from_point import extract_catchment_from_point
from hydromodpy.catchment.algorithms.flow_products import build_regional_flow_products
from hydromodpy.catchment.preprocess.catchment_capability import (
    CATCHMENT_DELINEATE,
    CATCHMENT_DOCUMENT_PATH,
    MASK_PATH,
    OUTLET_PATH,
    WATERSHED_LAYER,
    WATERSHED_PATH,
)
from hydromodpy.catchment.preprocess.catchment_worker import CONDITIONING, SNAP_METHOD, run
from hydromodpy.catchment.terrain.registry import DEFAULT_ENGINE_ID
from hydromodpy.cli.exit_codes import EXIT_CONFIG, EXIT_NOT_FOUND, EXIT_VALIDATION, exit_code_for
from hydromodpy.model.domain.capability import ACTIVE_CELLS_PATH
from hydromodpy.model.domain.worker import run as run_domain_build
from hydromodpy.schema.job.directory import JobDirectory
from hydromodpy.schema.job.documents import read_document
from hydromodpy.schema.job.layout import ALLOWED_JOB_ENTRIES
from hydromodpy.schema.job.seal import verify_job
from tests._helpers.geotiffs import write_geotiff
from tests._helpers.process_spies import (
    CHILD_PROCESSES_THE_JOB_SPAWNS,
    NETWORK_SPIES,
    WRITE_SPIES,
    is_local,
)

gpd = pytest.importorskip("geopandas")
rasterio = pytest.importorskip("rasterio")
pyogrio = pytest.importorskip("pyogrio")

pytestmark = pytest.mark.whitebox

CRS, CELL, SIZE, XMIN, YMAX, NODATA = "EPSG:2154", 25.0, 30, 300000.0, 6700750.0, -9999.0
X_OUTLET, Y_OUTLET = XMIN + 7.5 * CELL, YMAX - (SIZE - 1.5) * CELL
CATCHMENT_CELLS = 15 * SIZE


def _elevation() -> np.ndarray:
    rows, cols = np.indices((SIZE, SIZE))
    return 100.0 + 2.0 * np.minimum(np.abs(cols - 7), np.abs(cols - 22)) + (SIZE - 1 - rows)


def _dem(path: Path, *, crs: str | None = CRS, cell: float = CELL) -> Path:
    return write_geotiff(path, _elevation(), origin=(XMIN, YMAX), cell=cell, crs=crs, nodata=NODATA)


def _request(tmp_path: Path, **inputs: object) -> dict:
    document: dict[str, object] = {
        "dem": {"href": str(_dem(tmp_path / "dem.tif"))},
        "x_outlet": X_OUTLET,
        "y_outlet": Y_OUTLET,
        "snap_dist": 75.0,
    }
    document.update(inputs)
    return {"process": {"id": "catchment-delineate", "version": "1.0.0"}, "inputs": document}


def _staged(tmp_path: Path, document: dict, *, name: str = "job") -> JobDirectory:
    job = JobDirectory.create(tmp_path / name)
    job.request_path.write_text(json.dumps(document), encoding="utf-8")
    return job


@pytest.fixture
def sealed_job(tmp_path):
    job = _staged(tmp_path, _request(tmp_path))
    outcome = run(job, exit_code_for=exit_code_for)
    assert outcome.status == "successful", outcome.errors
    return job, outcome


def test_a_finished_job_is_sealed_with_one_polygon_and_a_mask_on_the_terrain_grid(sealed_job):
    job, outcome = sealed_job
    declared = {
        o.path.removeprefix("outputs/")
        for o in CATCHMENT_DELINEATE.outputs
        if o.path.startswith("outputs/")
    }

    assert job.is_sealed and verify_job(job).ok
    assert {entry.name for entry in job.root.iterdir()} <= ALLOWED_JOB_ENTRIES
    assert {entry.name for entry in job.outputs_dir.iterdir()} == declared
    assert read_document(job.manifest_path)["request_id"] == outcome.job_id

    layers = pyogrio.list_layers(job.resolve_output(WATERSHED_PATH))
    assert [tuple(layer) for layer in layers] == [(WATERSHED_LAYER, "Polygon")]
    polygon = gpd.read_file(job.resolve_output(WATERSHED_PATH))
    assert len(polygon) == 1 and polygon.crs == CRS
    assert polygon.geometry.area.iloc[0] == pytest.approx(CATCHMENT_CELLS * CELL**2)

    with (
        rasterio.open(str(job.resolve_output(MASK_PATH))) as mask,
        rasterio.open(str(job.root.parent / "dem.tif")) as terrain,
    ):
        assert (mask.shape, mask.transform, mask.crs) == (
            terrain.shape,
            terrain.transform,
            terrain.crs,
        )
        inside = mask.read(1) == 1
    assert inside.sum() == CATCHMENT_CELLS
    assert inside[:, :15].all() and not inside[:, 15:].any()


def test_the_document_gives_the_area_the_snapped_outlet_and_the_routing(sealed_job):
    job, _ = sealed_job
    document = read_document(job.resolve_output(CATCHMENT_DOCUMENT_PATH))
    outlet = gpd.read_file(job.resolve_output(OUTLET_PATH))

    assert document["area_m2"] == pytest.approx(CATCHMENT_CELLS * CELL**2)
    assert document["mask_cells"] == CATCHMENT_CELLS
    assert document["outlet"]["declared"] == {"x": X_OUTLET, "y": Y_OUTLET}
    assert document["outlet"]["snapped"] == {"x": X_OUTLET, "y": Y_OUTLET - CELL}
    assert document["outlet"]["snap_distance_m"] == pytest.approx(CELL)
    # Literals, not the defaults read back: a default of [geographic] that moves would change
    # what ``catchment-delineate@1`` cuts, and that change needs a version of its own.
    assert (CONDITIONING, SNAP_METHOD) == ("fill", "window")
    assert document["routing"]["conditioning"] == "fill"
    assert document["outlet"]["snap_method"] == "window"
    assert (outlet.geometry.x.iloc[0], outlet.geometry.y.iloc[0]) == (X_OUTLET, Y_OUTLET - CELL)


def test_it_cuts_the_catchment_a_run_cuts_on_the_same_terrain(sealed_job, tmp_path):
    """The run's two functions with the run's defaults give the same cells."""
    job, _ = sealed_job
    flow = build_regional_flow_products(
        dem_path=job.root.parent / "dem.tif",
        dem_out_dir_path=tmp_path / "run" / "routing",
        dem_correc_type=CONDITIONING,
        engine_id=DEFAULT_ENGINE_ID,
    )
    products = extract_catchment_from_point(
        x_outlet=X_OUTLET,
        y_outlet=Y_OUTLET,
        snap_dist=75,
        accumulation=flow.accumulation,
        output_dir=tmp_path / "run" / "catchment",
        snap_method=SNAP_METHOD,
        engine_id=DEFAULT_ENGINE_ID,
    )

    with (
        rasterio.open(products.watershed_tif) as by_run,
        rasterio.open(str(job.resolve_output(MASK_PATH))) as by_job,
    ):
        np.testing.assert_array_equal(by_job.read(1), by_run.read(1))


def test_domain_build_takes_the_polygon_as_its_mask_without_a_layer_name(sealed_job, tmp_path):
    """The chain a no-code workflow builds: the catchment bounds the domain."""
    job, _ = sealed_job
    domain_job = _staged(
        tmp_path,
        {
            "process": {"id": "domain-build", "version": "1.0.0"},
            "inputs": {
                "dem": {"href": str(job.root.parent / "dem.tif")},
                "depth_model": {"kind": "constant_thickness", "thickness": 30.0},
                "mask": {"href": str(job.resolve_output(WATERSHED_PATH))},
            },
        },
        name="domain",
    )

    outcome = run_domain_build(domain_job, exit_code_for=exit_code_for)

    assert outcome.status == "successful", outcome.errors
    with (
        rasterio.open(str(domain_job.resolve_output(ACTIVE_CELLS_PATH))) as active,
        rasterio.open(str(job.resolve_output(MASK_PATH))) as mask,
    ):
        np.testing.assert_array_equal(active.read(1).astype(bool), mask.read(1) == 1)


@pytest.mark.parametrize(
    ("inputs", "exit_code", "fragment"),
    [
        (lambda t: {"x_outlet": XMIN - 1000.0}, EXIT_VALIDATION, "falls outside the DEM raster"),
        (lambda t: {"dem": {"href": str(_dem(t / "bare.tif", crs=None))}}, EXIT_VALIDATION, "declares no CRS"),
        (lambda t: {"dem": {"href": str(_dem(t / "degrees.tif", crs="EPSG:4326", cell=0.001))}}, EXIT_VALIDATION, "not a projected CRS in metres"),
        (lambda t: {"dem": {"href": str(t / "absent.tif")}}, EXIT_NOT_FOUND, "is not a file"),
        (lambda t: {"dem": {"href": str(t / "dem.tif"), "sha256": "0" * 64}}, EXIT_VALIDATION, "the bytes are not the ones the job asked for"),
        (lambda t: {"snap_dist": 0.0}, EXIT_CONFIG, "snap_dist"),
        (lambda t: {"snap_dist": 75.9}, EXIT_CONFIG, "snap_dist"),
        (lambda t: {"outlet": {"x": 1.0}}, EXIT_CONFIG, "outlet"),
    ],
    ids=["outlet_off_the_terrain", "terrain_without_crs", "terrain_in_degrees", "terrain_absent", "terrain_bytes_not_pinned", "window_of_zero", "window_of_a_fraction_of_a_metre", "member_nobody_declares"],
)  # fmt: skip
def test_a_request_it_cannot_serve_fails_typed_unsealed_and_before_any_output(
    tmp_path, inputs, exit_code, fragment
):
    """A bad input is the caller's fault: a typed exit code, never the ``HMPY.E000`` of a bug."""
    job = _staged(tmp_path, _request(tmp_path, **inputs(tmp_path)))

    outcome = run(job, exit_code_for=exit_code_for)

    assert (outcome.status, outcome.exit_code) == ("failed", exit_code)
    assert fragment in json.dumps(outcome.errors), outcome.errors
    assert not job.is_sealed
    assert not job.outputs_dir.exists()


def test_two_requests_that_differ_only_by_the_spelling_of_a_number_are_one_job(tmp_path):
    first = _staged(tmp_path, _request(tmp_path), name="first")
    second = _staged(tmp_path, _request(tmp_path, snap_dist=75), name="second")

    assert run(first, exit_code_for=exit_code_for).job_id == (
        run(second, exit_code_for=exit_code_for).job_id
    )


RUN_JOB = """\
from hydromodpy.cli.exit_codes import exit_code_for
from hydromodpy.schema.job.directory import JobDirectory
from hydromodpy.catchment.preprocess.catchment_worker import run
"""


def _run_script(script: str, *args: object, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", script, *map(str, args)], env=dict(os.environ, HMP_NO_PROGRESS="1", **env),
                          capture_output=True, text=True, timeout=600, check=False)  # fmt: skip


@pytest.mark.allow_subprocess
def test_it_writes_nowhere_but_the_job_directory_it_was_given(tmp_path):
    """``writes_outside_jobdir`` is ``$TMPDIR``: the Whitebox engine hands the raster to its child
    interpreter through a folder there. Whitebox and GDAL also write in C where no Python spy sees,
    so the controlled ``HOME``, the empty scratch and the folder of the terrain afterwards cover
    what survives."""
    created, scratch, home = tmp_path / "created.json", tmp_path / "scratch", tmp_path / "home"
    scratch.mkdir()
    home.mkdir()
    job = _staged(tmp_path, _request(tmp_path))
    before = sorted(entry.name for entry in tmp_path.iterdir())
    script = WRITE_SPIES + "import json, os, sys\n" + RUN_JOB + (
        "outcome = run(JobDirectory.open(sys.argv[1]), exit_code_for=exit_code_for)\n"
        "real_bopen(sys.argv[2], 'w').write(json.dumps(seen))\n"
        "sys.exit(outcome.exit_code)\n"
    )  # fmt: skip

    completed = _run_script(script, job.root, created, TMPDIR=str(scratch), HOME=str(home))

    assert completed.returncode == 0, completed.stderr[-4000:]
    paths = [Path(entry).resolve() for entry in json.loads(created.read_text(encoding="utf-8"))]
    assert CATCHMENT_DELINEATE.writes_outside_jobdir == ("$TMPDIR",), "this gate is written against $TMPDIR alone; widen it first"  # fmt: skip
    outside = [p for p in paths if p != Path(os.devnull) and not p.is_relative_to(job.root.resolve()) and not p.is_relative_to(scratch.resolve())]  # fmt: skip
    assert not outside, f"it writes into {outside}, which it does not declare"
    assert list(scratch.iterdir()) == [], "it left something under TMPDIR"
    assert list(home.iterdir()) == [], "it left something in the user's home directory"
    assert sorted(entry.name for entry in tmp_path.iterdir()) == sorted([*before, "created.json"])
    assert {entry.name for entry in job.root.iterdir()} <= ALLOWED_JOB_ENTRIES


@pytest.mark.allow_subprocess
def test_the_only_hosts_it_contacts_are_the_ones_it_declares(tmp_path):
    """``reaches_network`` is empty. A resolved host is caught by name, a hardcoded address by
    address, and a child process by its executable. The gate name is pinned in
    ``tests/unit/schema/test_capability.py``."""
    seen = tmp_path / "seen.json"
    job = _staged(tmp_path, _request(tmp_path))
    script = NETWORK_SPIES + RUN_JOB + (
        "try:\n"
        "    outcome = run(JobDirectory.open(sys.argv[1]), exit_code_for=exit_code_for)\n"
        "finally:\n"
        "    open(sys.argv[2], 'w').write(json.dumps({'sentinel': sentinel, 'names': names, 'addrs': addrs, 'spawned': spawned}))\n"
        "sys.exit(outcome.exit_code)\n"
    )  # fmt: skip

    completed = _run_script(script, job.root, seen)

    assert completed.returncode == 0, completed.stderr[-4000:]
    recorded = json.loads(seen.read_text(encoding="utf-8"))
    sentinel = recorded["sentinel"]
    assert sentinel["names"] and sentinel["addrs"] and sentinel["spawned"], "a spy caught nothing of the harness's own, so it is not installed"  # fmt: skip
    declared = set(CATCHMENT_DELINEATE.reaches_network)
    undeclared = sorted({str(e[0]) for e in recorded["names"] if not is_local(e[0])} - declared)
    assert not undeclared, f"it resolves {undeclared}, which it does not declare"
    egress = sorted({str(e[0]) for e in recorded["addrs"] if not is_local(e[0])} - declared)
    assert not egress, f"it connects to {egress}, which it does not declare"
    children = sorted({Path(argv[0] if isinstance(argv, list) else argv).name for argv in recorded["spawned"]})  # fmt: skip
    # The Whitebox engine removes depressions in a child interpreter, isolated.py says why.
    accounted = sorted({*CHILD_PROCESSES_THE_JOB_SPAWNS, Path(sys.executable).name})
    assert children == accounted, f"it spawns {children}, beyond what is accounted for"
