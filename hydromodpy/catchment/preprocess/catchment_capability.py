"""``catchment-delineate``: a terrain and an outlet in, a sealed catchment out.

The capability gives the catchment polygon without a project and without a
groundwater model. A tool that only cuts basins, or that hands the polygon to
``data-request`` and ``domain-build`` as their mask, calls it with four inputs.

The request keeps the names of ``[geographic.catchment]``: ``x_outlet``,
``y_outlet`` and ``snap_dist``, the last in whole metres because a run routes
the window on whole metres. The coordinates are in the CRS of the DEM, which
is the working CRS of the job, and a DEM without a metric CRS is refused. The
conditioning (``fill``), the snap (``window``) and the terrain engine are the
defaults of a run, so the catchment is the one ``hmp run`` delineates on the same
DEM when ``[geographic]`` keeps those defaults. A run that breaches instead cuts
a basin that can differ by a few border cells. Each of the three becomes an
optional input only through a new minor version.

The default engine removes the depressions of the DEM in a child interpreter,
through a folder under ``$TMPDIR`` that it removes, so the job declares that
location and that child.

The polygon is one feature in one layer, so ``domain-build`` reads it as its
mask without a ``mask_layer``. The mask is written on the grid of the DEM.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

from hydromodpy.core.config_kit.base import HydroModelBase
from hydromodpy.core.config_kit.profile import Profile
from hydromodpy.core.exceptions import (
    CapabilityVersionMismatchError,
    ConfigValidationError,
    DataContractViolation,
    JobInputNotFoundError,
    JobUsageError,
    TerrainCapabilityError,
    TerrainError,
    TerrainProductError,
    TerrainRequestError,
)
from hydromodpy.schema.capability import CapabilityDecl, OutputDecl
from hydromodpy.schema.job.request import FileLink
from hydromodpy.schema.media_types import (
    GEOPACKAGE_MEDIA_TYPE,
    GEOTIFF_MEDIA_TYPE,
    JSON_MEDIA_TYPE,
)

CAPABILITY_ID = "catchment-delineate"
CAPABILITY_VERSION = "1.0.0"

CATCHMENT_SCHEMA = "hmp-catchment/v1"
"""The profile ``catchment.json`` conforms to. Resolves to nothing, by design."""

WATERSHED_LAYER = "watershed"
"""The one layer of ``watershed.gpkg``, the name a mask reader finds alone."""

OUTLET_LAYER = "outlet"
"""The one layer of ``outlet.gpkg``."""


class CatchmentDelineateRequest(HydroModelBase):
    """The ``inputs`` member of a ``catchment-delineate`` request."""

    dem: Annotated[FileLink, Profile.USER] = Field(
        description=(
            "elevation raster carrying its own metric CRS and an axis-aligned grid of "
            "square cells; band 1 is routed, and its grid is the grid of the mask"
        ),
    )
    x_outlet: Annotated[float, Profile.USER] = Field(
        description="Easting of the outlet in the CRS of the dem, in metres.",
        examples=[352400.0],
    )
    y_outlet: Annotated[float, Profile.USER] = Field(
        description="Northing of the outlet in the CRS of the dem, in metres.",
        examples=[6788300.0],
    )
    snap_dist: Annotated[int, Profile.USER] = Field(
        gt=0,
        description=(
            "Width in whole metres of the square window the outlet is moved inside, centred "
            "on the declared point, onto the cell of largest flow accumulation. The window "
            "reaches floor(snap_dist / (2 * cell size)) cells on each side, so a value equal "
            "to the cell size moves nothing."
        ),
        examples=[150],
    )


WATERSHED_PATH = "outputs/watershed.gpkg"
MASK_PATH = "outputs/watershed.tif"
OUTLET_PATH = "outputs/outlet.gpkg"
CATCHMENT_DOCUMENT_PATH = "outputs/catchment.json"

CATCHMENT_DELINEATE = CapabilityDecl(
    id=CAPABILITY_ID,
    version=CAPABILITY_VERSION,
    title="Catchment polygon from a terrain and an outlet",
    description=(
        "Conditions the terrain, routes the flow over it, moves the outlet onto the "
        "flow network inside its window and delineates the catchment that drains "
        "to it, as one polygon, a mask on the grid of the terrain and a document "
        "that gives its area and the outlet it was cut from."
    ),
    keywords=("hydrology", "catchment", "watershed", "outlet", "delineation"),
    request_model=CatchmentDelineateRequest,
    outputs=(
        OutputDecl(
            id="watershed",
            title="Catchment polygon, one feature in one layer",
            path=WATERSHED_PATH,
            media_type=GEOPACKAGE_MEDIA_TYPE,
            roles=("data", "primary"),
            extra={"hmp:layer": WATERSHED_LAYER},
        ),
        OutputDecl(
            id="mask",
            title="Catchment cells on the grid of the terrain",
            path=MASK_PATH,
            media_type=GEOTIFF_MEDIA_TYPE,
            roles=("data",),
            extra={"hmp:values": {"1": "inside"}},
        ),
        OutputDecl(
            id="outlet",
            title="Outlet the catchment was cut from, after the snap",
            path=OUTLET_PATH,
            media_type=GEOPACKAGE_MEDIA_TYPE,
            roles=("data",),
            extra={"hmp:layer": OUTLET_LAYER},
        ),
        OutputDecl(
            id="catchment",
            title="Area, outlet, terrain digest and the routing that cut the catchment",
            path=CATCHMENT_DOCUMENT_PATH,
            media_type=JSON_MEDIA_TYPE,
            roles=("metadata",),
            extra={"hmp:conformsTo": [CATCHMENT_SCHEMA]},
        ),
        OutputDecl(
            id="inputset",
            title="Resolved, hashed, licence-annotated input set",
            path="inputset.json",
            media_type=JSON_MEDIA_TYPE,
            roles=("metadata", "provenance"),
        ),
        OutputDecl(
            id="outcome",
            title="Typed job outcome",
            path="outcome.json",
            media_type=JSON_MEDIA_TYPE,
            roles=("metadata",),
        ),
    ),
    exceptions=(
        JobUsageError,
        CapabilityVersionMismatchError,
        ConfigValidationError,
        JobInputNotFoundError,
        DataContractViolation,
        TerrainRequestError,
        TerrainCapabilityError,
        TerrainProductError,
        TerrainError,
    ),
    env=("HMP_NO_PROGRESS", "HMP_VERBOSITY", "TMPDIR"),
    # The routing rasters go to a scratch folder inside the job directory, which
    # the job removes before the seal. The Whitebox engine removes depressions in
    # a child interpreter and hands it the raster through a folder under $TMPDIR,
    # which it removes too. The test that runs the capability with a controlled
    # TMPDIR and HOME is what holds this to be true.
    writes_outside_jobdir=("$TMPDIR",),
    reaches_network=(),
)
"""The capability that cuts a catchment out of a terrain."""


__all__ = [
    "CAPABILITY_ID",
    "CAPABILITY_VERSION",
    "CATCHMENT_DELINEATE",
    "CATCHMENT_DOCUMENT_PATH",
    "CATCHMENT_SCHEMA",
    "MASK_PATH",
    "OUTLET_LAYER",
    "OUTLET_PATH",
    "WATERSHED_LAYER",
    "WATERSHED_PATH",
    "CatchmentDelineateRequest",
]
