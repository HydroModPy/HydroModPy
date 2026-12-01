"""Shared Pydantic bases for the configs of point and station time-series variables.

The mixins hold the CSV column names, the station selection and the cache options that
every chronicle variable declares. ``Sim2GridSourceConfig`` and ``LakeChronicleSourceConfig``
add the ``source`` field and its check for the variables that differ only by name.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, ClassVar, Literal, Self

from pydantic import Field, field_validator, model_validator

from hydromodpy.core.config_kit.base import HydroModelBase
from hydromodpy.core.config_kit.field_metadata import field_metadata
from hydromodpy.core.config_kit.profile import Profile
from hydromodpy.core.config_kit.types import StationName


def registered_section_source(source: str, variable: str) -> str:
    """Return *source* when a ``[data.<variable>]`` section may name it.

    What a section may write in ``source =`` is ``file`` plus every source
    registered for that section, plugins included. The list lives on the source
    registry and nowhere beside it, so adding a source and describing it are one
    act, and the refusal names what this installation serves.

    Raises
    ------
    ValueError
        When the name is served by no source of that section, so pydantic
        places the fault on the field being read.
    """
    from hydromodpy.core.plugin_registry import check_registered_name
    from hydromodpy.data.source.registry import ENTRY_POINT_GROUP, data_sources

    return check_registered_name(
        str(source).strip(),
        (*data_sources.names(variable), "file"),
        key=f"data.{variable}.sources.source",
        group=ENTRY_POINT_GROUP,
    )


class UrlSourceFieldsMixin(HydroModelBase):
    """The ``url``, ``sha256`` and ``license`` fields a ``source = "url"`` entry reads.

    A section declares the mixin when the ``url`` source is registered for it:
    a single file the section reads from the user's own disk or from a URL.
    The checks themselves live in :class:`~hydromodpy.data.source.url.UrlSourceOptions`,
    built once here, so the sha256 motif and the URL guard sit in one place
    whatever section writes them.
    """

    url: Annotated[str | None, Profile.USER] = Field(
        default=None,
        description="Remote URL of the one file this source reads.",
    )
    sha256: Annotated[str | None, Profile.USER] = Field(
        default=None,
        description="SHA256 checksum pinning the downloaded file, 64 hexadecimal digits.",
    )
    license: Annotated[str | None, Profile.USER] = Field(
        default=None,
        description=(
            "Licence of the downloaded file, written to its sidecar. Unset means undetermined."
        ),
    )

    @model_validator(mode="after")
    def _check_the_url_source(self) -> Self:
        source = getattr(self, "source", None)
        if self.url is None:
            if source == "url":
                raise ValueError("url source requires 'url'.")
            return self
        from hydromodpy.data.source.url import UrlSourceOptions

        UrlSourceOptions(url=self.url, sha256=self.sha256, license=self.license)
        return self


class TimeseriesColumnsMixin(HydroModelBase):
    """Shared CSV column-name grammar for point/station time series.

    The defaults follow the SANDRE-style CSV convention used across every
    existing timeseries variable in HydroModPy.
    """

    col_id: Annotated[str, Profile.DEV] = Field(
        default="id",
        description="Column name for the station identifier in location files.",
    )
    col_x: Annotated[str, Profile.DEV] = Field(
        default="x",
        description="Column name for the X coordinate in location files.",
    )
    col_y: Annotated[str, Profile.DEV] = Field(
        default="y",
        description="Column name for the Y coordinate in location files.",
    )
    col_crs: Annotated[str, Profile.DEV] = Field(
        default="crs",
        description="Column name for the CRS in location files.",
    )
    col_datetime: Annotated[str, Profile.USER] = Field(
        default="datetime",
        description="Name of the column that holds the dates in your chronicle CSV files.",
    )
    col_value: Annotated[str, Profile.USER] = Field(
        default="value",
        description="Name of the column that holds the values in your chronicle CSV files.",
    )
    default_crs: Annotated[str, Profile.DEV] = Field(
        default="EPSG:4326",
        description="Default CRS used when a location file omits the CRS column.",
    )


class TimeseriesSelectionMixin(HydroModelBase):
    """Shared station selection, mask, and cache grammar for timeseries variables."""

    station_ids: Annotated[list[StationName] | None, Profile.USER] = Field(
        default=None,
        description=(
            "Station identifiers to select, whether stations are read from a custom "
            "source or fetched from an API source such as Hub'Eau. For a station "
            "source of hydrometry, recharge or runoff, unset means the station of the "
            "section (data.<variable>.station, else [site] gauge), and a list that "
            "leaves that station out is refused. A file source that writes no path "
            "reads the folder of its variable in the workspace, data/<variable>/."
        ),
        json_schema_extra=field_metadata(site_scoped=True),
    )
    extent: Annotated[
        Literal["watershed", "study_area"] | None,
        Profile.DEV,
    ] = Field(
        default=None,
        description=(
            "Retrieve on the project extent rather than on this source's own filters. Only whether it is SET matters to the loaders; the two literals are not told apart, and a standard project run clips on the delineated watershed either way, through the mask the loader fills in. Declared at DEV level for that reason: a project run neither needs it nor changes with it."
        ),
    )
    force_refresh: Annotated[bool, Profile.USER] = Field(
        default=False,
        description="Download this source again instead of reading the cache.",
    )
    mask_path: Annotated[Path | None, Profile.USER] = Field(
        default=None,
        description=(
            "Optional SHP/GPKG/GeoJSON/TIF mask to spatially filter stations "
            "or clip gridded sources."
        ),
        json_schema_extra=field_metadata(site_scoped=True),
    )
    source_unit: Annotated[str | None, Profile.USER] = Field(
        default=None,
        description=(
            "Optional source unit for custom gridded .nc/.tif inputs. "
            "When omitted for NetCDF, units are inferred from variable metadata."
        ),
    )


class SectionStationMixin(HydroModelBase):
    """The station a catchment series section reads, when it is not the gauge."""

    station: Annotated[StationName | None, Profile.USER] = Field(
        default=None,
        description=(
            "Code of the chronicle this section reads in a station source, the <code> of "
            "<variable>_custom_<code>_<start>_<end>_<step>.csv in a folder of chronicles. "
            "Unset, it is [site] gauge. A source whose station_ids leaves it out is "
            "refused. In a [sites] project a column of the site table can fill it."
        ),
        examples=["J301433001"],
        json_schema_extra=field_metadata(site_scoped=True),
    )


class SparseStationFallbackMixin(HydroModelBase):
    """Shared fallback search behavior for sparse-station timeseries variables."""

    fallback_search_radius_km: Annotated[float | None, Profile.DEV] = Field(
        default=None,
        gt=0.0,
        description=(
            "Maximum search radius (km) used to find a fallback station when "
            "no observation is available inside the requested bbox."
        ),
    )


class Sim2GridSourceConfig(TimeseriesColumnsMixin, TimeseriesSelectionMixin):
    """Source of a variable read from custom files or from the SIM2 EDR products.

    A subclass declares ``VARIABLE_NAME``, the section it serves, and ``path``,
    because the ``InputFile`` role of that field is the name of the variable.
    What ``source =`` may name is checked on the registry, so a source installed
    beside this build is nameable here without this file knowing it.
    """

    VARIABLE_NAME: ClassVar[str] = ""
    """The ``[data.<name>]`` section this config serves, named by each subclass."""

    source: Annotated[str, Profile.USER] = Field(
        ...,
        description=(
            "Data provider: 'file' for user CSV files, or the id of a source registered "
            "for this variable's section, such as 'sim2' for the SIM2 EDR API."
        ),
    )

    @field_validator("source")
    @classmethod
    def _check_the_source_is_served_for_this_variable(cls, source: str) -> str:
        if not cls.VARIABLE_NAME:
            raise ValueError(
                "a source config that checks its names needs its VARIABLE_NAME, and this "
                "subclass declares none"
            )
        return registered_section_source(source, cls.VARIABLE_NAME)

    @model_validator(mode="after")
    def _check_source_requirements(self) -> Self:
        if self.source == "file" and self.path is None:
            raise ValueError(
                "File source requires 'path' (directory with location + chronicles, or a .nc/.tif file)."
            )
        return self


class LakeChronicleSourceConfig(TimeseriesColumnsMixin, TimeseriesSelectionMixin):
    """Source of a lake chronicle read from user files, one station per ``lake_id``.

    A subclass declares ``path``, because the ``InputFile`` role of that field
    is the name of the variable.
    """

    source: Annotated[Literal["file"], Profile.USER] = Field(
        ..., description="Data provider: 'file' for user files."
    )

    @model_validator(mode="after")
    def _check_source_requirements(self) -> Self:
        if self.source == "file" and self.path is None:
            raise ValueError("File source requires 'path' (directory with location + chronicles).")
        return self


__all__ = [
    "LakeChronicleSourceConfig",
    "SectionStationMixin",
    "Sim2GridSourceConfig",
    "SparseStationFallbackMixin",
    "TimeseriesColumnsMixin",
    "TimeseriesSelectionMixin",
    "registered_section_source",
]
