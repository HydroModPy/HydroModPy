"""Validated schema for the top-level ``[data]`` TOML section.

The role of this module is strictly declarative:

- normalize and validate ``data.types``,
- validate nested sections of active data variables,
- validate dedicated typed sections (currently ``data.geology`` and
  ``data.oceanic``).

Inference rules (domain/process-driven activation) are intentionally
implemented elsewhere in ``data.loading.planner``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from hydromodpy.core.config_kit.base import HydroModelBase
from hydromodpy.core.config_kit.profile import Profile
from hydromodpy.data.loading._dispatch import VARIABLE_SPECS, get_config_class
from hydromodpy.data.variables.dem.config import DemConfig
from hydromodpy.data.variables.geology.config import GeologyConfig
from hydromodpy.model.forcing.volume_closure import VolumeClosureConfig

# The sibling typed configs are referenced only as forward refs in the field
# declarations below; they are imported lazily at runtime (inside
# ``from_toml_section`` / ``_rebuild_forward_refs``) to avoid circular imports.
# This TYPE_CHECKING block makes those names visible to static analysis without
# importing anything at runtime.
if TYPE_CHECKING:
    from hydromodpy.data.variables.crossings.config import CrossingsConfig
    from hydromodpy.data.variables.curve_number.config import CurveNumberConfig
    from hydromodpy.data.variables.forcing_series import (
        EtpConfig,
        PrecipitationConfig,
        RadiationConfig,
    )
    from hydromodpy.data.variables.hydrography.config import HydrographyConfig
    from hydromodpy.data.variables.hydrometry.config import HydrometryConfig
    from hydromodpy.data.variables.impervious.config import ImperviousConfig
    from hydromodpy.data.variables.infiltration_ratio.config import InfiltrationRatioConfig
    from hydromodpy.data.variables.intermittency.config import IntermittencyConfig
    from hydromodpy.data.variables.lake_abacus.config import LakeAbacusConfig
    from hydromodpy.data.variables.lake_bathymetry.config import LakeBathymetryConfig
    from hydromodpy.data.variables.lake_geometry.config import LakeGeometryConfig
    from hydromodpy.data.variables.lake_series import (
        LakeInflowConfig,
        LakeLevelsConfig,
        LakeOutflowConfig,
        LakeWithdrawalConfig,
    )
    from hydromodpy.data.variables.piezometry.config import PiezometryConfig
    from hydromodpy.data.variables.recharge.config import RechargeConfig
    from hydromodpy.data.variables.sim2_series import (
        HumidityConfig,
        RunoffConfig,
        SoilMoistureConfig,
        TemperatureConfig,
        WindConfig,
    )
    from hydromodpy.data.variables.user_rasters import (
        LayerBaseConfig,
        PropertyMapConfig,
        SoilCapacityConfig,
        SubstratumConfig,
    )
    from hydromodpy.data.variables.water_quality.config import WaterQualityConfig

DATA_VARIABLES = tuple(sorted(VARIABLE_SPECS))


from hydromodpy.data.variables.oceanic.config import OceanicConfig  # noqa: E402


class DataConfig(HydroModelBase):
    """Top-level ``[data]`` configuration for the data variables.

    The `types` list declares user-requested data variables. The effective
    active set can also include planner-inferred variables deduced from other
    sections (domain, flow) depending on `inference_mode`.

    For each active type, the matching nested section can be validated dynamically:
    - `geology` already uses its dedicated Pydantic model (`GeologyConfig`),
    - `oceanic` uses `OceanicConfig`,
    - the other data families are kept as validated mappings for now.

    Use this model for validation only. Runtime activation order is represented
    by ``DataLoadPlan`` and loaded by ``DataLoader``.
    """

    types: Annotated[list[str], Profile.USER] = Field(
        default_factory=list,
        description=(
            "Ordered list of data variables explicitly requested in [data]. "
            "The launcher may append inferred types deduced from other sections "
            "(for example domain.zone_ids, a [flow.bc.stream] table). "
            "Allowed values: " + ", ".join(f"'{t}'" for t in DATA_VARIABLES) + "."
        ),
    )
    inference_mode: Annotated[Literal["warn", "strict"], Profile.USER] = Field(
        default="warn",
        description=(
            "Policy applied when the planner infers types not explicitly listed "
            "in data.types. "
            "'warn': keep inferred types and continue even if data.<type> is missing. "
            "'strict': raise when an inferred type has no explicit data.<type> section "
            "(except geology, which can use its default typed config)."
        ),
    )
    crossings: Annotated[CrossingsConfig | None, Profile.USER] = Field(
        default=None,
        description=(
            "Crossings configuration (roads, railways, bridges, weirs and dams laid across "
            "the channels, read by [geographic.crossings])."
        ),
    )
    dem: Annotated[DemConfig | None, Profile.USER] = Field(
        default=None,
        description="DEM configuration used when 'dem' is listed in data.types.",
    )
    geology: Annotated[GeologyConfig | None, Profile.USER] = Field(
        default=None,
        description="Geology configuration used when 'geology' is listed in data.types.",
    )
    hydrography: Annotated[HydrographyConfig | None, Profile.USER] = Field(
        default=None,
        description="Hydrography configuration (stream network vector data).",
    )
    hydrometry: Annotated[HydrometryConfig | None, Profile.USER] = Field(
        default=None,
        description="Hydrometry configuration (discharge time-series).",
    )
    intermittency: Annotated[IntermittencyConfig | None, Profile.USER] = Field(
        default=None,
        description="Intermittency configuration (ONDE stream flow-state observations).",
    )
    lake_abacus: Annotated[LakeAbacusConfig | None, Profile.USER] = Field(
        default=None,
        description="Lake abacus configuration (stage-volume-area lookup table).",
    )
    lake_bathymetry: Annotated[LakeBathymetryConfig | None, Profile.USER] = Field(
        default=None,
        description="Lake bathymetry configuration (lake-bed elevation raster).",
    )
    lake_geometry: Annotated[LakeGeometryConfig | None, Profile.USER] = Field(
        default=None,
        description="Lake geometry configuration (lake/reservoir footprint vector).",
    )
    lake_inflow: Annotated[LakeInflowConfig | None, Profile.USER] = Field(
        default=None,
        description="Lake inflow configuration (observed inflow volumetric time series).",
    )
    lake_levels: Annotated[LakeLevelsConfig | None, Profile.USER] = Field(
        default=None,
        description="Lake levels configuration (observed water-level time series).",
    )
    lake_outflow: Annotated[LakeOutflowConfig | None, Profile.USER] = Field(
        default=None,
        description="Lake outflow configuration (observed outflow volumetric time series).",
    )
    lake_withdrawal: Annotated[LakeWithdrawalConfig | None, Profile.USER] = Field(
        default=None,
        description="Lake withdrawal configuration (observed withdrawal volumetric time series).",
    )
    oceanic: Annotated[OceanicConfig | None, Profile.USER] = Field(
        default=None,
        description=("Oceanic configuration used when 'oceanic' is listed in data.types."),
    )
    piezometry: Annotated[PiezometryConfig | None, Profile.USER] = Field(
        default=None,
        description="Piezometry configuration (groundwater level time-series).",
    )
    water_quality: Annotated[WaterQualityConfig | None, Profile.USER] = Field(
        default=None,
        description="Water quality configuration (physico-chemical parameters).",
    )
    recharge: Annotated[RechargeConfig | None, Profile.USER] = Field(
        default=None,
        description="Recharge data: a synthetic series, custom files or SIM2 grids, in mm/day.",
    )
    runoff: Annotated[RunoffConfig | None, Profile.USER] = Field(
        default=None,
        description="Runoff configuration (surface runoff time series).",
    )
    precipitation: Annotated[PrecipitationConfig | None, Profile.USER] = Field(
        default=None,
        description="Precipitation configuration (liquid and solid precipitation).",
    )
    etp: Annotated[EtpConfig | None, Profile.USER] = Field(
        default=None,
        description="ETP configuration (potential evapotranspiration).",
    )
    temperature: Annotated[TemperatureConfig | None, Profile.USER] = Field(
        default=None,
        description="Temperature configuration (air temperature time series).",
    )
    wind: Annotated[WindConfig | None, Profile.USER] = Field(
        default=None,
        description="Wind configuration (wind speed time series).",
    )
    humidity: Annotated[HumidityConfig | None, Profile.USER] = Field(
        default=None,
        description="Humidity configuration (relative humidity time series).",
    )
    radiation: Annotated[RadiationConfig | None, Profile.USER] = Field(
        default=None,
        description="Radiation configuration (atmospheric and visible radiation).",
    )
    soil_moisture: Annotated[SoilMoistureConfig | None, Profile.USER] = Field(
        default=None,
        description="Soil moisture configuration (soil moisture index).",
    )
    substratum: Annotated[SubstratumConfig | None, Profile.USER] = Field(
        default=None,
        description="Substratum configuration (aquifer-bottom raster, elevation or thickness).",
    )
    layer_base: Annotated[LayerBaseConfig | None, Profile.USER] = Field(
        default=None,
        description=(
            "Layer base configuration (one elevation raster per named layer base, read by "
            "[domain.layers] with genmtd_lay = 'surfaces')."
        ),
    )
    property_map: Annotated[PropertyMapConfig | None, Profile.USER] = Field(
        default=None,
        description=(
            "Property map configuration (one raster per named map, read by a "
            "[flow.param.<id>.field] of kind 'raster', one value per pixel)."
        ),
    )
    soil_capacity: Annotated[SoilCapacityConfig | None, Profile.USER] = Field(
        default=None,
        description=(
            "Soil capacity configuration (RU raster read by the soil reservoir, "
            "[flow.sinks_sources.recharge.soil])."
        ),
    )
    impervious: Annotated[ImperviousConfig | None, Profile.USER] = Field(
        default=None,
        description=(
            "Sealed share of the ground, 0 to 1 per pixel, read by the soil reservoir in "
            "place of its impervious_fraction ([flow.sinks_sources.recharge.soil])."
        ),
    )
    infiltration_ratio: Annotated[InfiltrationRatioConfig | None, Profile.USER] = Field(
        default=None,
        description=(
            "Share of the soil excess that reaches the aquifer, 0 to 1 per pixel, read by "
            "the soil reservoir in place of its infiltration_ratio "
            "([flow.sinks_sources.recharge.soil]); the rest runs off."
        ),
    )
    curve_number: Annotated[CurveNumberConfig | None, Profile.USER] = Field(
        default=None,
        description=(
            "SCS curve number (AMC II), read by the soil reservoir in place of its "
            "curve_number ([flow.sinks_sources.recharge.soil]): a raster, or a land cover "
            "(OCS GE, WorldCover, a raster of a named legend) read in the GCN250 table."
        ),
    )

    volume_closure: Annotated[VolumeClosureConfig | None, Profile.USER] = Field(
        default=None,
        description=(
            "Volume closure: the loaded recharge and runoff are multiplied by one factor F "
            "so their multi-year mean matches the gauged discharge (Abherve 2022, eq. 12). "
            "The section turns it on. Alone or with a window, F is computed against the "
            "gauge in [data.hydrometry]; with factor, F is written by hand and no gauge is "
            "read."
        ),
    )

    @field_validator("types", mode="before")
    @classmethod
    def _validate_types_list(cls, value):
        # Accept explicit omission as "no type declared".
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("data.types must be a list of strings")
        return value

    @field_validator("types")
    @classmethod
    def _normalize_types(cls, value: list[str]) -> list[str]:
        # Canonicalization policy: trim/lowercase + keep first occurrence order.
        out: list[str] = []
        seen: set[str] = set()
        for raw_item in value:
            type_name = str(raw_item).strip().lower()
            if type_name == "":
                raise ValueError("data.types cannot contain empty values")
            if type_name not in DATA_VARIABLES:
                allowed = ", ".join(DATA_VARIABLES)
                raise ValueError(f"Unsupported data type '{type_name}'. Allowed values: {allowed}")
            if type_name in seen:
                continue
            seen.add(type_name)
            out.append(type_name)
        return out

    @field_validator("inference_mode", mode="before")
    @classmethod
    def _normalize_inference_mode(cls, value):
        if value is None:
            return "warn"
        text = str(value).strip().lower()
        if text not in {"warn", "strict"}:
            raise ValueError(
                "data.inference_mode must be 'warn' or 'strict'. "
                "'warn' keeps inferred types even when data.<type> is missing; "
                "'strict' requires explicit data.<type> sections."
            )
        return text

    @model_validator(mode="before")
    @classmethod
    def _default_active_geology(cls, value):
        if not isinstance(value, Mapping):
            return value
        payload = dict(value)
        raw_types = payload.get("types", [])
        if isinstance(raw_types, list) and "geology" in {
            str(item).strip().lower() for item in raw_types
        }:
            payload.setdefault("geology", {})
        return payload

    @model_validator(mode="after")
    def _validate_declared_sections(self) -> DataConfig:
        # Post-validation coherence:
        # - active geology always has a typed config object (default if omitted),
        # - typed configs (oceanic, hydrometry, piezometry, water_quality) are
        #   accepted as BaseModel instances,
        # - remaining untyped families must be mappings.
        for type_name in self.types:
            if type_name == "geology":
                if self.geology is None:
                    raise ValueError("data.geology must be a mapping when geology is active")
                continue
            section_value = getattr(self, type_name, None)
            if section_value is None:
                continue
            if isinstance(section_value, BaseModel):
                continue
            if not isinstance(section_value, dict):
                raise ValueError(f"data.{type_name} must be a mapping when provided")
        return self

    @model_validator(mode="after")
    def _volume_closure_has_what_it_reads(self) -> DataConfig:
        closure = self.volume_closure
        if closure is None:
            return self
        if "recharge" not in self.types:
            raise ValueError(
                "[data.volume_closure] multiplies the loaded recharge, and data.types does not "
                'list "recharge". Add "recharge" with its [data.recharge] section, or remove '
                "[data.volume_closure]."
            )
        if closure.from_gauge and "hydrometry" not in self.types:
            raise ValueError(
                "[data.volume_closure] computes F against the gauge, and data.types does not "
                'list "hydrometry". Add "hydrometry" with its [data.hydrometry] section, or '
                "write factor = <number> to skip the gauge."
            )
        return self

    def with_resolved_types(
        self,
        resolved_types: Sequence[str],
    ) -> DataConfig:
        """Return a validated copy using planner-resolved active types.

        This helper is used by the launcher after inference so downstream code
        can continue reading ``cfg.data`` only, without carrying a separate
        unresolved/partial variant. The defaults stay defaults: a run seals what its
        configuration was given, and spelling them out would make a key of each.
        """
        normalized_types = self._normalize_types(self._validate_types_list(list(resolved_types)))
        payload = self.model_dump(mode="python", exclude_unset=True)
        payload["types"] = normalized_types
        # Keep geology behavior symmetrical with declarative path: if geology is
        # activated by inference, ensure a default typed section exists.
        if "geology" in normalized_types and payload.get("geology") is None:
            payload["geology"] = GeologyConfig()
        return type(self).model_validate(payload)

    @classmethod
    def from_toml_section(
        cls,
        section_data: Any,
        *,
        base_dir: Path,
        workspace_data_dir: Path | None = None,
    ) -> DataConfig:
        """Load one ``[data]`` TOML section and validate active sub-sections.

        Dynamic validation rules:

        - if a type is listed in ``data.types`` and has a dedicated Pydantic
          model, that model is applied here;
        - otherwise the section is validated as a plain mapping for now.
        """
        if section_data is None:
            section_data = {}
        if not isinstance(section_data, Mapping):
            raise ValueError("TOML section must be a mapping for DataConfig")

        payload = dict(section_data)
        raw_types = payload.get("types", [])
        normalized_types = cls._normalize_types(cls._validate_types_list(raw_types))
        payload["types"] = normalized_types

        # Typed config models of every variable, resolved from VARIABLE_SPECS.
        typed_sections = {name: get_config_class(name) for name in VARIABLE_SPECS}

        # Validate/normalize only active families to keep config permissive for
        # inactive optional sections.
        for type_name in normalized_types:
            section_payload = payload.get(type_name)

            if type_name == "geology" and section_payload is None:
                payload["geology"] = GeologyConfig()
                continue

            if section_payload is None:
                # Every other loader needs its section to know where the data
                # comes from. Refused here, so `hmp check` says it,
                # rather than at the data step of a run.
                raise ValueError(
                    f"data.types lists '{type_name}' but the file has no "
                    f"[data.{type_name}] section. Add the section with its sources, "
                    f"or remove '{type_name}' from data.types."
                )
            if not isinstance(section_payload, Mapping):
                raise ValueError(f"TOML section 'data.{type_name}' must be a mapping")

            section_dict = dict(section_payload)
            model_cls = typed_sections.get(type_name)

            if model_cls is not None:
                _resolve_section_paths(
                    section_dict,
                    model_cls,
                    base_dir,
                    workspace_data_dir=workspace_data_dir,
                    role_hint=type_name,
                )
                payload[type_name] = model_cls.model_validate(section_dict)
            else:
                payload[type_name] = section_dict

        # Also validate typed sections that are present even if not in types
        # (e.g. user provides [data.hydrometry] without adding "hydrometry" to types).
        for type_name, model_cls in typed_sections.items():
            if type_name in normalized_types:
                continue
            section_payload = payload.get(type_name)
            if section_payload is None or isinstance(section_payload, BaseModel):
                continue
            if isinstance(section_payload, Mapping):
                section_dict = dict(section_payload)
                _resolve_section_paths(
                    section_dict,
                    model_cls,
                    base_dir,
                    workspace_data_dir=workspace_data_dir,
                    role_hint=type_name,
                )
                payload[type_name] = model_cls.model_validate(section_dict)

        return cls.model_validate(payload)


def _rebuild_forward_refs() -> None:
    """Resolve forward references for typed data variable config fields."""
    classes = (get_config_class(name) for name in VARIABLE_SPECS)
    DataConfig.model_rebuild(_types_namespace={cls.__name__: cls for cls in classes})


_rebuild_forward_refs()


def _is_path_field(annotation) -> bool:
    """Return ``True`` for ``Path`` or ``Optional[Path]`` annotations."""
    if annotation is Path:
        return True
    return Path in getattr(annotation, "__args__", ())


def _inner_model_type(annotation) -> type[BaseModel] | tuple[type[BaseModel], ...] | None:
    """Return the inner BaseModel type(s) for ``list[SomeModel]`` annotations.

    Handles both plain ``list[Model]`` and ``list[Annotated[A | B, ...]]``
    discriminated unions (returns the tuple of variant classes in the latter
    case).
    """
    import typing

    args = getattr(annotation, "__args__", ())
    origin = getattr(annotation, "__origin__", None)
    if origin is list and args:
        inner = args[0]
        if isinstance(inner, type) and issubclass(inner, BaseModel):
            return inner
        # Annotated[A | B, ...] or A | B
        inner_origin = typing.get_origin(inner)
        inner_args = typing.get_args(inner)
        if inner_origin is typing.Annotated:
            inner = inner_args[0]
            inner_origin = typing.get_origin(inner)
            inner_args = typing.get_args(inner)
        # Union of BaseModel variants
        import types as _types

        if inner_origin in (typing.Union, _types.UnionType):
            variants = tuple(
                a for a in inner_args if isinstance(a, type) and issubclass(a, BaseModel)
            )
            if variants:
                return variants
    for arg in args:
        if isinstance(arg, type) and issubclass(arg, BaseModel):
            return arg
    return None


def _select_union_variant(
    variants: tuple[type[BaseModel], ...],
    payload: Mapping[str, Any],
) -> type[BaseModel] | None:
    """Pick the variant whose discriminator literal matches ``payload``.

    Inspects the first field with a ``Literal`` annotation across variants
    (typically ``source``) and matches its single literal value.
    """
    import typing

    for variant in variants:
        for field_name, field_info in variant.model_fields.items():
            annotation = field_info.annotation
            origin = typing.get_origin(annotation)
            if origin is not typing.Literal:
                continue
            literals = typing.get_args(annotation)
            if len(literals) == 1 and payload.get(field_name) == literals[0]:
                return variant
            break
    return None


def _resolve_section_paths(
    data: dict[str, Any],
    model_cls: type[BaseModel],
    base: Path,
    *,
    workspace_data_dir: Path | None = None,
    role_hint: str | None = None,
) -> None:
    """Resolve relative paths and ``~`` in one config section dict (in-place).

    Recurses into ``list[BaseModel]`` fields to resolve paths in nested
    sub-models (e.g. ``sources`` lists containing ``path`` fields).

    A workspace name, ``workspace:<name>``, is read under
    ``<workspace_data_dir>/<role>/`` for a field marked ``InputFile``. A file
    source of station chronicles that writes no path reads that folder itself,
    ``data/<role>/``, when the workspace data folder is known. A bare
    file name is refused when the file is not at the project root, and the
    refusal gives the workspace name to write when the file is in the folder
    of its variable.
    """
    from hydromodpy.core.toml_io.paths import (
        WORKSPACE_SECTION_FOLDER,
        BareInputNameError,
        bare_name_refusal,
        is_bare_filename,
        resolve_declared_path,
    )
    from hydromodpy.core.tracking.input_file import input_file_role

    fields = model_cls.model_fields
    if (
        workspace_data_dir is not None
        and data.get("source") == "file"
        and not data.get("path")
        and "station_ids" in fields
        and "path" in fields
        and input_file_role(fields["path"]) is not None
    ):
        data["path"] = WORKSPACE_SECTION_FOLDER

    for field_name, field_info in model_cls.model_fields.items():
        value = data.get(field_name)
        if _is_path_field(field_info.annotation):
            if isinstance(value, str) and value:
                role = input_file_role(field_info)
                resolved = resolve_declared_path(
                    value, base_dir=base, role=role, data_dir=workspace_data_dir
                )
                if is_bare_filename(value) and not resolved.exists():
                    raise BareInputNameError(
                        bare_name_refusal(
                            value, role=role or role_hint, data_dir=workspace_data_dir
                        )
                    )
                data[field_name] = str(resolved)
            continue

        # Recurse into list[BaseModel] fields (e.g. sources). Supports
        # plain models and discriminated unions of models.
        inner = _inner_model_type(field_info.annotation)
        if inner is not None and isinstance(value, list):
            for item in value:
                if not isinstance(item, dict):
                    continue
                if isinstance(inner, tuple):
                    variant_cls = _select_union_variant(inner, item)
                    if variant_cls is None:
                        continue
                else:
                    variant_cls = inner
                _resolve_section_paths(
                    item,
                    variant_cls,
                    base,
                    workspace_data_dir=workspace_data_dir,
                    role_hint=role_hint,
                )
