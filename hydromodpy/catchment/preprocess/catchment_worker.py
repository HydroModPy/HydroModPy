"""``catchment-delineate``, executed: a terrain and an outlet in, a catchment out.

The job is a capability for outside tools. No ``hmp`` command and no step of a run starts it. A
tool stages a job directory, whose contract is in ``hydromodpy/schema/job/``, and calls
``catchment_worker.run(job, exit_code_for=...)``. Only the tests in
``tests/integration/catchment/`` call it inside this repository.

The body calls the two functions a run calls, :func:`build_regional_flow_products` then
:func:`extract_catchment_from_point`, with the defaults of ``[geographic]`` and
``[geographic.catchment]``, so the catchment is the one a run with those defaults delineates on
the same DEM. The
routing rasters go to ``scratch/`` inside the job, which is removed before the seal.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import geopandas as gpd
import rasterio
from shapely.geometry import Point

from hydromodpy.catchment.algorithms.catchment_from_point import extract_catchment_from_point
from hydromodpy.catchment.algorithms.flow_products import build_regional_flow_products
from hydromodpy.catchment.algorithms.job_inputs import (
    output_records,
    read_raster_input,
    refuse_a_file_that_is_not_the_one_asked_for,
    resolve_input_file,
)
from hydromodpy.catchment.preprocess.catchment_capability import (
    CATCHMENT_DELINEATE,
    CATCHMENT_DOCUMENT_PATH,
    CATCHMENT_SCHEMA,
    MASK_PATH,
    OUTLET_LAYER,
    OUTLET_PATH,
    WATERSHED_LAYER,
    WATERSHED_PATH,
    CatchmentDelineateRequest,
)
from hydromodpy.catchment.preprocess.catchment_config import OutletCatchDef
from hydromodpy.catchment.preprocess.geographic_config import GeographicConfig
from hydromodpy.catchment.terrain.dem_contract import (
    check_dem_header,
    check_dem_outlet,
    check_dem_values,
    read_dem_header,
)
from hydromodpy.catchment.terrain.port import stamp
from hydromodpy.catchment.terrain.registry import DEFAULT_ENGINE_ID, terrain_engines
from hydromodpy.core.exceptions import DataContractViolation
from hydromodpy.core.io.file_digest import sha256_and_size
from hydromodpy.schema.job.directory import JobDirectory
from hydromodpy.schema.job.documents import write_document
from hydromodpy.schema.job.inputset import InputResource, InputSet, build_inputset, inline_resource
from hydromodpy.schema.job.outcome import JobOutcome
from hydromodpy.schema.job.request import (
    check_process,
    content_address,
    read_request,
    requested_outputs,
    validate_inputs,
)
from hydromodpy.schema.job.worker import ExitCodeMapper, run_job, seal_successful
from hydromodpy.schema.media_types import GEOTIFF_MEDIA_TYPE

CONDITIONING = GeographicConfig.model_fields["dem_correc_type"].default
"""How a run conditions the DEM when ``[geographic]`` says nothing."""

SNAP_METHOD = OutletCatchDef.model_fields["snap_method"].default
"""Where a run moves the outlet when ``[geographic.catchment]`` says nothing."""

SCRATCH_DIRNAME = "scratch"
"""The folder of the routing rasters inside the job, gone before the seal."""


@dataclass(frozen=True, slots=True)
class ResolvedCatchmentRequest:
    """A checked request, the DEM it names and the work it addresses."""

    inputs: CatchmentDelineateRequest
    dem_path: Path
    dem_digest: str
    dem_bytes: int
    dem_crs: Any
    cell_size_m: float
    effective_inputs: dict[str, Any]
    job_id: str
    warnings: tuple[str, ...]


def run(job: JobDirectory, *, exit_code_for: ExitCodeMapper) -> JobOutcome:
    """Execute ``catchment-delineate`` inside *job* and return what happened.

    The loop is :func:`hydromodpy.schema.job.worker.run_job`: a sealed
    directory is reused or refused, a failure becomes a failed outcome.
    """
    return run_job(
        job,
        decl=CATCHMENT_DELINEATE,
        resolve=_resolve,
        execute=_execute,
        exit_code_for=exit_code_for,
    )


def _resolve(job: JobDirectory) -> ResolvedCatchmentRequest:
    """Read and check the request before a byte is written into the job."""
    decl = CATCHMENT_DELINEATE
    request = read_request(job)
    warnings = list(check_process(request, decl))
    warnings.extend(
        f"request carries the envelope member {member!r}, which this process ignores"
        for member in request.undeclared_members
    )
    inputs = cast(CatchmentDelineateRequest, validate_inputs(request, decl))
    requested_outputs(request, decl)

    dem_path = resolve_input_file(job, inputs.dem.href, member="dem")
    dem_digest, dem_bytes = sha256_and_size(dem_path)
    refuse_a_file_that_is_not_the_one_asked_for(
        inputs.dem.sha256, digest=dem_digest, href=inputs.dem.href, member="dem"
    )
    dem_crs, cell_size_m, band_count = read_raster_input(
        inputs.dem.href,
        path=dem_path,
        member="dem",
        read=lambda source: _checked_terrain(source, inputs),
    )
    if band_count > 1:
        warnings.append(
            f"input dem {inputs.dem.href!r} carries {band_count} bands; band 1 is routed "
            "and the others are ignored"
        )

    effective_inputs = {
        "dem": {"sha256": dem_digest},
        "x_outlet": inputs.x_outlet,
        "y_outlet": inputs.y_outlet,
        "snap_dist": inputs.snap_dist,
    }
    return ResolvedCatchmentRequest(
        inputs=inputs,
        dem_path=dem_path,
        dem_digest=dem_digest,
        dem_bytes=dem_bytes,
        dem_crs=dem_crs,
        cell_size_m=cell_size_m,
        effective_inputs=effective_inputs,
        job_id=content_address(
            process_id=decl.id, process_version=decl.version, inputs=effective_inputs
        ),
        warnings=tuple(warnings),
    )


def _checked_terrain(source: Any, inputs: CatchmentDelineateRequest) -> tuple[Any, float, int]:
    """Refuse a terrain a run would refuse, and return its CRS, cell size and band count.

    The checks are the ones ``hmp run`` makes on its DEM before it routes it: a
    projected CRS in metres, a square grid that is not rotated, values in the
    contract bounds, and an outlet on a cell that holds a value.
    """
    header = read_dem_header(source)
    try:
        check_dem_header(header, routing_res_m=float(abs(source.transform.a)))
        check_dem_values(source, header)
        check_dem_outlet(source, header, x=inputs.x_outlet, y=inputs.y_outlet)
    except DataContractViolation as exc:
        # The reasons travel in ``failures``, which the problem object of the
        # outcome does not render. A caller outside this process reads the detail.
        reasons = " ".join(exc.context.get("failures") or ())
        raise DataContractViolation(f"input dem {inputs.dem.href!r}: {reasons}") from exc
    return source.crs, float(abs(source.transform.a)), source.count


def _execute(job: JobDirectory, resolved: ResolvedCatchmentRequest, started_at: str) -> JobOutcome:
    """Do the work of a resolved request and seal what it produced."""
    job.ensure_workspace()
    scratch = job.root / SCRATCH_DIRNAME
    try:
        _produce(job, resolved, scratch=scratch)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    engine = terrain_engines.get(DEFAULT_ENGINE_ID)
    return seal_successful(
        job,
        decl=CATCHMENT_DELINEATE,
        job_id=resolved.job_id,
        inputset=_build_inputset(resolved),
        backend={
            "name": engine.engine_id,
            "version": engine.engine_version,
            "digest": stamp(engine.engine_id, engine.engine_version),
        },
        outputs=lambda: output_records(job, CATCHMENT_DELINEATE),
        warnings=resolved.warnings,
        started_at=started_at,
    )


def _produce(job: JobDirectory, resolved: ResolvedCatchmentRequest, *, scratch: Path) -> None:
    """Delineate the catchment as a run does and leave the four artifacts in ``outputs/``."""
    inputs = resolved.inputs
    flow = build_regional_flow_products(
        dem_path=resolved.dem_path,
        dem_out_dir_path=scratch / "routing",
        dem_correc_type=CONDITIONING,
        engine_id=DEFAULT_ENGINE_ID,
    )
    products = extract_catchment_from_point(
        x_outlet=inputs.x_outlet,
        y_outlet=inputs.y_outlet,
        snap_dist=inputs.snap_dist,
        accumulation=flow.accumulation,
        output_dir=scratch / "catchment",
        snap_method=SNAP_METHOD,
        engine_id=DEFAULT_ENGINE_ID,
    )

    boundary = gpd.read_file(products.watershed_shp)
    if boundary.empty:
        raise DataContractViolation(
            f"the catchment of the outlet ({inputs.x_outlet}, {inputs.y_outlet}) holds no cell"
        )
    if boundary.crs is None:
        boundary = boundary.set_crs(resolved.dem_crs)
    polygon = gpd.GeoDataFrame(geometry=[boundary.union_all()], crs=boundary.crs)
    area_m2 = float(polygon.geometry.area.iloc[0])
    polygon["area_m2"] = area_m2
    polygon.to_file(job.resolve_output(WATERSHED_PATH), layer=WATERSHED_LAYER, driver="GPKG")

    shutil.copyfile(products.watershed_tif, job.resolve_output(MASK_PATH))
    with rasterio.open(str(job.resolve_output(MASK_PATH))) as mask:
        mask_cells = int((mask.read(1) == 1).sum())

    x_snapped = float(products.x_outlet_snapped)
    y_snapped = float(products.y_outlet_snapped)
    outlet = gpd.GeoDataFrame(
        {
            "x_outlet": [inputs.x_outlet],
            "y_outlet": [inputs.y_outlet],
            "snap_distance_m": [float(products.snap_distance_m)],
        },
        geometry=[Point(x_snapped, y_snapped)],
        crs=polygon.crs,
    )
    outlet.to_file(job.resolve_output(OUTLET_PATH), layer=OUTLET_LAYER, driver="GPKG")

    write_document(
        job.resolve_output(CATCHMENT_DOCUMENT_PATH),
        _catchment_document(
            resolved,
            area_m2=area_m2,
            mask_cells=mask_cells,
            snapped=(x_snapped, y_snapped),
            snap_distance_m=float(products.snap_distance_m),
        ),
    )


def _catchment_document(
    resolved: ResolvedCatchmentRequest,
    *,
    area_m2: float,
    mask_cells: int,
    snapped: tuple[float, float],
    snap_distance_m: float,
) -> dict[str, Any]:
    """Return ``catchment.json``: what was cut, from where, and how."""
    engine = terrain_engines.get(DEFAULT_ENGINE_ID)
    inputs = resolved.inputs
    return {
        "schema": CATCHMENT_SCHEMA,
        "crs": resolved.dem_crs.to_string(),
        "area_m2": area_m2,
        "mask_cells": mask_cells,
        "outlet": {
            "declared": {"x": inputs.x_outlet, "y": inputs.y_outlet},
            "snapped": {"x": snapped[0], "y": snapped[1]},
            "snap_distance_m": snap_distance_m,
            "snap_dist": inputs.snap_dist,
            "snap_method": SNAP_METHOD,
        },
        "dem": {"sha256": resolved.dem_digest, "cell_size_m": resolved.cell_size_m},
        "routing": {
            "conditioning": CONDITIONING,
            "engine": engine.engine_id,
            "engine_version": engine.engine_version,
        },
    }


def _build_inputset(resolved: ResolvedCatchmentRequest) -> InputSet:
    """Record what the job consumed: the DEM and the parameters."""
    parameters = dict(resolved.effective_inputs)
    parameters.pop("dem")
    return build_inputset(
        [
            InputResource(
                name="dem",
                role="dem",
                href=resolved.inputs.dem.href,
                media_type=resolved.inputs.dem.type or GEOTIFF_MEDIA_TYPE,
                bytes=resolved.dem_bytes,
                sha256=resolved.dem_digest,
            ),
            inline_resource("parameters", role="parameters", value=parameters, pointer="/inputs"),
        ]
    )


__all__ = [
    "run",
]
