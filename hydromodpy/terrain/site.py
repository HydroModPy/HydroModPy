"""The [geographic] section: where the site comes from, and the function that builds it.

A synthetic site is built from a formula. A real site reads its DEM and is cut to the
catchment of an outlet by the terrain engine (`delineate.py`).
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from hydromodpy.errors import ConfigError
from hydromodpy.terrain.dem import Site, SyntheticSite, synthetic_site


class CatchmentOptions(BaseModel):
    """[geographic.catchment] how the catchment is cut from the DEM."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["from_outlet_coord", "whole_dem"] = "from_outlet_coord"
    x_outlet: float | None = Field(None, description="x of the outlet, in the CRS of the project.")
    y_outlet: float | None = Field(None, description="y of the outlet, in the CRS of the project.")
    snap_dist: float = Field(
        150.0, ge=0, description="Search radius to move the outlet onto the stream, in m."
    )
    buff_area: str | float = Field(
        "10% of sqrt(area)", description="Buffer around the catchment box, in m or as a share."
    )


class GeographicOptions(BaseModel):
    """[geographic] the site of the model."""

    model_config = ConfigDict(extra="forbid")
    source_mode: Literal["synthetic", "dem"] = "dem"
    crs_project: str = Field(
        "EPSG:2154", description="Projected CRS of every layer of the project."
    )
    dem_path: Path | None = Field(None, description="DEM raster, relative to the data root.")
    dem_correc_type: Literal["breach", "fill"] = "breach"
    terrain_engine: str = Field("whitebox", description="Terrain engine of TERRAIN_ENGINES.")
    synthetic: SyntheticSite | None = None
    catchment: CatchmentOptions = Field(default_factory=CatchmentOptions)


def build_site(options: GeographicOptions, data_root: Path, work: Path) -> Site:
    """The site of the model: a synthetic rectangle, or the catchment cut from the DEM."""
    if options.source_mode == "synthetic":
        return synthetic_site(options.synthetic or SyntheticSite(), crs=options.crs_project)
    from hydromodpy.terrain.delineate import catchment_site

    if options.dem_path is None:
        raise ConfigError(
            "[geographic] source_mode = 'dem' needs dem_path, set it in the project file",
            code="E102",
        )
    dem = options.dem_path if options.dem_path.is_absolute() else data_root / options.dem_path
    return catchment_site(dem, options.catchment, options.dem_correc_type, work)
