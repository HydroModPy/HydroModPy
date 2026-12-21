"""The [geographic] section: where the site comes from and how the terrain is prepared.

A synthetic site is built from a formula. A real site is cut from a DEM that the data step
gives, by the terrain engine (`delineate.py`). Every key and default is the one of
HydroModPy 2.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hydromodpy.terrain.bed import BedRegularization
from hydromodpy.terrain.corrections import Crossings, EnforceLakes
from hydromodpy.terrain.dem import SyntheticSite
from hydromodpy.terrain.streams import RiverNetwork
from hydromodpy.units import Length, parse, read_si

SQRT_AREA_FORM = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*%\s*of\s*sqrt\(\s*area\s*\)\s*$", re.I)
"""The written-out form of the 2023 rule: "10% of sqrt(area)"."""

DEM_EXTENT_KINDS = frozenset({"dem", "bbox"})
"""Kinds whose domain is a piece of the DEM, with no catchment delineated in it."""

REFUSED_KEYS = {
    "enforce_streams": (
        "the base model puts drains on the top of every cell and never snaps the network "
        "to the observed streams, delete the key"
    ),
    "dam_carve": (
        "the dam carve of the ground is removed, it flattened a corridor below the thalweg "
        "and the cell drainage already makes the water cross the dam, delete the "
        "[geographic.dam_carve] table"
    ),
}

MISSING_CATCHMENT = (
    "geographic.catchment.kind is required when geographic.source_mode = 'standard'. Add a "
    "[geographic.catchment] table with kind = 'dem', 'bbox', 'from_outlet_coord' or "
    "'from_polyg_shp'"
)


def normalize_buff_area(value: float | str) -> float | str:
    """`buff_area` in the one form that says which rule it selects, as the v2 sealed it.

    "10%" is an area increase, "150.0 m" a distance (a text with no unit is metres),
    "10% of sqrt(area)" the 2023 rule written out and a bare number the same rule
    (10 per cent of the square root of the area in km2, in km). Normalising twice gives
    the same value.
    """
    if isinstance(value, str):
        token = value.strip()
        if not token:
            raise ValueError("geographic.catchment.buff_area cannot be empty")
        written_out = SQRT_AREA_FORM.match(token)
        if written_out:
            percent = float(written_out.group(1))
            if percent <= 0.0:
                raise ValueError("geographic.catchment.buff_area percent must be > 0")
            return f"{percent:g}% of sqrt(area)"
        if token.endswith("%"):
            percent = float(token[:-1].strip())
            if percent <= 0.0:
                raise ValueError("geographic.catchment.buff_area percent must be > 0")
            return f"{int(percent)}%" if percent.is_integer() else f"{percent!r}%"
        number, unit = parse(token)
        metres = float(read_si(token, "length")) if unit else number
        if metres <= 0.0:
            raise ValueError("geographic.catchment.buff_area distance must be > 0")
        return f"{metres!r} m"
    percent = float(value)
    if percent <= 0.0:
        raise ValueError("geographic.catchment.buff_area percent must be > 0")
    return percent


BUFF_AREA_DESCRIPTION = (
    "Margin around the watershed polygon. '10%' enlarges the catchment area by that share. "
    "A length ('500 m', '2 km') is a distance. '10% of sqrt(area)' and a bare number mean "
    "10 per cent of the square root of the area in km2, in km. The distance is snapped to "
    "the DEM grid."
)


class CatchmentBase(BaseModel):
    """What every catchment definition shares."""

    model_config = ConfigDict(extra="forbid")
    dem_resolution: Length | None = Field(
        None,
        gt=0,
        description=(
            "Cell size the DEM is aggregated to before anything is delineated, in m. Each "
            "coarse cell is the mean of the fine pixels it covers. Unset keeps the DEM pixel. "
            "A value finer than the DEM pixel is refused."
        ),
    )


class DemCatchment(CatchmentBase):
    """[geographic.catchment] kind = "dem": the domain is the extent of the DEM."""

    kind: Literal["dem"] = "dem"


class BboxCatchment(CatchmentBase):
    """[geographic.catchment] kind = "bbox": the domain is a rectangle cut from the DEM."""

    kind: Literal["bbox"] = "bbox"
    xmin: float = Field(description="West edge in m, in the CRS of the project.")
    ymin: float = Field(description="South edge in m, in the CRS of the project.")
    xmax: float = Field(description="East edge in m, in the CRS of the project.")
    ymax: float = Field(description="North edge in m, in the CRS of the project.")

    @model_validator(mode="after")
    def _edges_in_order(self) -> BboxCatchment:
        if not (self.xmin < self.xmax and self.ymin < self.ymax):
            raise ValueError(
                "geographic.catchment: the rectangle needs xmin < xmax and ymin < ymax, got "
                f"xmin = {self.xmin:g}, xmax = {self.xmax:g}, ymin = {self.ymin:g}, "
                f"ymax = {self.ymax:g}"
            )
        return self


class TxtCatchment(CatchmentBase):
    """[geographic.catchment] kind = "txt": a text grid, refused when the project loads."""

    kind: Literal["txt"] = "txt"
    cell_size: Length = Field(gt=0, description="Cell size of the text grid, in m.")

    @model_validator(mode="after")
    def _not_implemented(self) -> TxtCatchment:
        raise ValueError(
            "geographic.catchment.kind = 'txt' is not implemented, nothing rasterises an XYZ "
            "text grid. Use 'dem' with a raster, or 'from_outlet_coord' or 'from_polyg_shp' "
            "with a regional DEM"
        )


class OutletCatchment(CatchmentBase):
    """[geographic.catchment] kind = "from_outlet_coord": the watershed of an outlet."""

    kind: Literal["from_outlet_coord"] = "from_outlet_coord"
    x_outlet: float = Field(description="Easting of the outlet in m, in the CRS of the project.")
    y_outlet: float = Field(description="Northing of the outlet in m, in the CRS of the project.")
    snap_dist: Length = Field(
        gt=0,
        description=(
            "Side in m of the square window the outlet moves in. The window reaches "
            "floor(snap_dist / (2 * cell)) cells on each side, so a value equal to the cell "
            "moves nothing."
        ),
    )
    snap_method: Literal["window", "jenson"] = Field(
        "window",
        description=(
            "'window' takes the cell of largest flow accumulation of the window. 'jenson' "
            "takes the nearest cell of the stream network drawn from the DEM with the "
            "threshold of [geographic.river_network], and refuses a window with none."
        ),
    )
    buff_area: float | str = Field(description=BUFF_AREA_DESCRIPTION)

    @field_validator("buff_area", mode="before")
    @classmethod
    def _normalize(cls, value: Any) -> Any:
        return normalize_buff_area(value)


class PolygonCatchment(CatchmentBase):
    """[geographic.catchment] kind = "from_polyg_shp": the watershed is a polygon file."""

    kind: Literal["from_polyg_shp"] = "from_polyg_shp"
    polyg_shp_path: Path = Field(description="Watershed polygon file.")
    buff_area: float | str = Field(description=BUFF_AREA_DESCRIPTION)

    @field_validator("buff_area", mode="before")
    @classmethod
    def _normalize(cls, value: Any) -> Any:
        return normalize_buff_area(value)


Catchment = Annotated[
    DemCatchment | BboxCatchment | TxtCatchment | OutletCatchment | PolygonCatchment,
    Field(discriminator="kind"),
]


class CappedBreach(BaseModel):
    """[geographic.capped_breach] the limits of dem_correc_type = "capped_breach"."""

    model_config = ConfigDict(extra="forbid")
    max_depth: Length = Field(
        0.5,
        gt=0,
        description=(
            "Largest cumulative lowering of one breach path, in m. It is a sum over the cells "
            "of a path, not the depth of one cell. A depression whose cheapest breach costs "
            "more is filled."
        ),
    )
    max_distance: Length = Field(
        200.0,
        gt=0,
        description=(
            "Longest breach path, in m, counted as ceil(max_distance / cell) cells along the "
            "path. A depression with no way out within it is filled."
        ),
    )


def missing_threshold_refusal(river_network: RiverNetwork, needed_by: str) -> str | None:
    """Why a network that `needed_by` switches on has no threshold, or None."""
    key = "threshold_area_km2" if river_network.threshold_mode == "area_km2" else "threshold_cells"
    value = getattr(river_network, key)
    if value is not None and float(value) > 0.0:
        return None
    example = "threshold_area_km2 = 0.5" if key == "threshold_area_km2" else "threshold_cells = 500"
    return (
        f"{needed_by} needs the river network drawn from the DEM, and [geographic.river_network] "
        f"gives no {key} for threshold_mode = {river_network.threshold_mode!r}. Set {key} "
        f"under [geographic.river_network], for example {example}"
    )


class GeographicOptions(BaseModel):
    """[geographic] the site of the model."""

    model_config = ConfigDict(extra="forbid")
    source_mode: Literal["standard", "synthetic"] = Field(
        "standard",
        description=(
            "'standard' cuts the domain from a DEM, an outlet or a polygon "
            "([geographic.catchment]). 'synthetic' builds one analytical site from "
            "[geographic.synthetic]."
        ),
    )
    catchment: Catchment | None = Field(
        None, description="How the domain is defined. Required when source_mode is 'standard'."
    )
    crs_project: str | None = Field(
        None, description="Projected CRS of every output. Unset takes the CRS of the DEM."
    )
    dem_correc_type: Literal["breach", "fill", "capped_breach"] = Field(
        "fill",
        description=(
            "How the DEM is conditioned before the catchment is delineated. 'fill' raises each "
            "closed depression to its spill level. 'breach' carves a path through the barrier "
            "of each depression with no limit. 'capped_breach' breaches within the limits of "
            "[geographic.capped_breach] and fills what the limits refused. A DEM declared "
            "'conditioned' by its source is not conditioned again."
        ),
    )
    capped_breach: CappedBreach | None = Field(
        None, description="Limits of 'capped_breach', used only with that dem_correc_type."
    )
    terrain_engine: str = Field(
        "whitebox_workflows", description="Terrain engine, a key of TERRAIN_ENGINES."
    )
    domain_extent: Literal["box", "watershed_buff", "watershed"] = Field(
        "box",
        description=(
            "DEM surface the domain uses. 'box' keeps the buffered rectangle, 'watershed_buff' "
            "the catchment with its buffer ring and 'watershed' the catchment only."
        ),
    )
    synthetic: SyntheticSite = Field(
        default_factory=SyntheticSite, description="The analytical site of source_mode 'synthetic'."
    )
    river_network: RiverNetwork = Field(default_factory=RiverNetwork)
    enforce_lakes: EnforceLakes = Field(default_factory=EnforceLakes)
    crossings: Crossings = Field(default_factory=Crossings)
    bed_regularization: BedRegularization = Field(default_factory=BedRegularization)
    write_intermediates: bool = Field(
        False, description="Keep the intermediate rasters and layers of the terrain step."
    )

    @model_validator(mode="before")
    @classmethod
    def _refuse_removed_keys(cls, data: Any) -> Any:
        if isinstance(data, dict):
            for key, advice in REFUSED_KEYS.items():
                if key in data:
                    raise ValueError(f"{key!r} is not accepted any more: {advice}")
        return data

    @model_validator(mode="after")
    def _check_the_catchment(self) -> GeographicOptions:
        if self.source_mode == "standard" and self.catchment is None:
            raise ValueError(MISSING_CATCHMENT)
        return self

    @model_validator(mode="after")
    def _check_capped_breach_section(self) -> GeographicOptions:
        if self.capped_breach is not None and self.dem_correc_type != "capped_breach":
            raise ValueError(
                "[geographic.capped_breach] sets the limits of dem_correc_type = 'capped_breach', "
                f"and dem_correc_type is {self.dem_correc_type!r}, which has none. Remove the "
                "section or select 'capped_breach'"
            )
        return self

    @model_validator(mode="after")
    def _check_jenson_snap_has_a_network(self) -> GeographicOptions:
        if getattr(self.catchment, "snap_method", "window") == "jenson":
            refusal = missing_threshold_refusal(
                self.river_network, "geographic.catchment.snap_method = 'jenson'"
            )
            if refusal is not None:
                raise ValueError(refusal)
        return self

    @model_validator(mode="after")
    def _check_sections_on_the_channel_tree(self) -> GeographicOptions:
        """Refuse a notch or a bed regularization with no channel tree or no catchment."""
        support = None
        if self.source_mode == "synthetic":
            support = "a synthetic support"
        elif self.catchment is not None and self.catchment.kind in DEM_EXTENT_KINDS:
            support = f"kind = {self.catchment.kind}"
        if self.crossings.enabled and not self.river_network.enabled:
            raise ValueError(
                "[geographic.crossings] enabled = true needs [geographic.river_network] "
                "enabled = true. The notch follows the channel tree the DEM generates, so "
                "without it there is no channel to cut"
            )
        if self.crossings.enabled and support:
            raise ValueError(
                "[geographic.crossings] cuts a delineated catchment. It needs "
                f"kind = 'from_outlet_coord' or 'from_polyg_shp', not {support}"
            )
        if self.bed_regularization.enabled and not self.river_network.enabled:
            raise ValueError(
                "[geographic.bed_regularization] enabled = true needs [geographic.river_network] "
                "enabled = true. The bed is fitted along the channel tree the DEM generates, so "
                "without it there is no bed"
            )
        if self.bed_regularization.enabled and support:
            raise ValueError(
                "[geographic.bed_regularization] fits the bed of a delineated catchment. It "
                f"needs kind = 'from_outlet_coord' or 'from_polyg_shp', not {support}"
            )
        return self
