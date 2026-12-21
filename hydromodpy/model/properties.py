"""Hydraulic aquifer properties: K, Kv (K33), Sy, Ss, and full K tensor (K22, angles).

Each property under `[flow.param.<id>]` is mapped to `(nlay, n)` SI arrays from a uniform
value, a zonal support (area-weighted arithmetic mean sum_z f_{i,z} v_z), or a property raster
(geometric mean for conductivities following Matheron 1967, arithmetic otherwise). An optional
`VerticalProfile` scales each layer by f(z) at depth z (m) below ground (exponential decay or
tabulated). Vertical conductivity is K33 = Kv when declared, else K / vka. Units: K, K22, K33
in m/s; Sy dimensionless; Ss in 1/m; angles in degrees.
"""

from __future__ import annotations

import csv
import math
import warnings
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Discriminator, Tag, model_validator

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Grid
from hydromodpy.model.column import Column, ConstantThickness
from hydromodpy.model.layers import Layers, layer_proportions
from hydromodpy.model.profile import VerticalProfile, layer_depths, vertical_factor
from hydromodpy.model.raster import raster_cells
from hydromodpy.model.supports import Support, ZoneFractions, zone_fractions
from hydromodpy.terrain.dem import Raster
from hydromodpy.units import parse, to_si

PROPERTY_IDS = ("K", "Kv", "Sy", "Ss", "K22", "angle1", "angle2", "angle3")
K_TENSOR_IDS = ("K22", "angle1", "angle2", "angle3")
CATCHMENT = "catchment"
"""Zone name of a value that holds on the whole catchment."""

CONDUCTIVITY_IDS = ("K", "Kv", "K22")
TRANSIENT_DEFAULTS = {"Sy": (0.05, "-"), "Ss": (1e-5, "1/m")}
RETIRED_IDS = {
    "k": "K",
    "kv": "Kv",
    "K33": "Kv",
    "k33": "Kv",
    "SY": "Sy",
    "sy": "Sy",
    "S": "Sy",
    "s": "Sy",
    "SS": "Ss",
    "ss": "Ss",
    "k22": "K22",
}
NEVER_READ_IDS = {"Kz": "Kv", "Kx": "K", "Ky": "K22"}
KINDS = {
    "K": "velocity",
    "Kv": "velocity",
    "K22": "velocity",
    "Sy": "fraction",
    "Ss": "inverse_length",
    "angle1": "fraction",
    "angle2": "fraction",
    "angle3": "fraction",
}
BOUNDS = {
    "K": ("hydraulic conductivity", 1e-14, 1e2, "m/s"),
    "Kv": ("vertical hydraulic conductivity", 1e-14, 1e2, "m/s"),
    "K22": ("second-axis hydraulic conductivity", 1e-14, 1e2, "m/s"),
    "Sy": ("specific yield", 1e-6, 1.0, "-"),
    "Ss": ("specific storage", 1e-12, 1e-3, "1/m"),
    "angle1": ("K-tensor azimuth angle1 (deg)", -360.0, 360.0, "-"),
    "angle2": ("K-tensor dip angle2 (deg)", -90.0, 90.0, "-"),
    "angle3": ("K-tensor rotation angle3 (deg)", -360.0, 360.0, "-"),
}
# Five equal layers over 2.5 decay lengths of an exponential profile put the layered
# transmissivity within about 1 % of its integral; fewer layers sample it more coarsely.
MIN_PROFILE_LAYERS = 5


# -- SI conversion and mapping -----------------------------------------------------------


def _unit_token(unit: str | None) -> str | None:
    return None if unit is None else (unit.strip() or None)


def _bounded(pid: str, value: float, where: str | None = None) -> float:
    if pid in BOUNDS:
        label, low, high, unit = BOUNDS[pid]
        if not low <= value <= high:
            place = "" if where is None else f" in {where}"
            raise ValueError(f"{label} ({pid}){place} = {value} outside [{low}, {high}] {unit}.")
    return value


def _bounded_cells(pid: str, values: np.ndarray, covered: np.ndarray | None, layer: int) -> None:
    if pid not in BOUNDS:
        return
    label, low, high, unit = BOUNDS[pid]
    outside = ~((values >= low) & (values <= high))
    if covered is not None:
        outside &= covered
    if outside.any():
        first = int(np.flatnonzero(outside)[0])
        raise ConfigError(
            f"{label} ({pid}) layer {layer + 1}: {int(outside.sum())}/{values.size} cell(s) "
            f"outside [{low}, {high}] {unit} (first cell {first}: {values[first]}).",
            code="E101",
        )


def si_value(pid: str, raw: float | str, unit: str, where: str | None = None) -> float:
    """Convert a scalar or unit-tagged string (`'1e-5 m/s'`) to SI and check physical bounds."""
    kind = KINDS.get(pid, "fraction")
    unit = _unit_token(unit)
    number, inline = parse(raw) if isinstance(raw, str) else (float(raw), "")
    inline = _unit_token(inline) or ""
    if inline and unit and float(to_si(1.0, inline, kind)) != float(to_si(1.0, unit, kind)):
        raise ValueError(f"{pid}.value mixes conflicting units: {inline!r} and {unit!r}.")
    return _bounded(pid, float(to_si(number, inline or unit or None, kind)), where)


def zone_values(pid: str, field: Heterogeneous) -> dict[str, float]:
    """Return `{zone_key: si_value}` from inline `values` or a CSV table."""
    if field.values_source == "inline":
        raw = field.values
    else:
        with Path(field.values_csv_file).open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        for column in (field.csv_key_column, field.csv_value_column):
            if not rows or column not in rows[0]:
                raise ConfigError(
                    f"flow.param.{pid}: file {field.values_csv_file} has no column {column!r}.",
                    code="E101",
                )
        raw = {r[field.csv_key_column].strip(): r[field.csv_value_column] for r in rows}
    return {str(k): si_value(pid, v, field.unit, f"zone {k!r}") for k, v in raw.items()}


def declared_values(params: Mapping[str, ParamOptions]) -> dict[str, dict[str, float]]:
    """The value the user declared for each property, `{property: {zone: SI value}}`.

    It is the value before the vertical profile, so a decay with depth does not change it. A
    uniform property has one zone, the catchment. A property read from a map has no single
    value, so its value is NaN.
    """
    declared = {}
    for pid, param in params.items():
        match param.field:
            case Homogeneous(value=value, unit=unit):
                declared[pid] = {CATCHMENT: si_value(pid, value, unit)}
            case Heterogeneous() as zones:
                declared[pid] = zone_values(pid, zones)
            case RasterField():
                declared[pid] = {CATCHMENT: float("nan")}
    return declared


def k33_of(K: np.ndarray, kv: np.ndarray | None, vka: float) -> np.ndarray:
    """Vertical hydraulic conductivity (m/s): explicit `kv` field or `K / vka`."""
    if kv is not None:
        if vka != 1.0:
            raise ConfigError(
                f"Both Kv field and vertical anisotropy vka={vka} are set; provide only one.",
                code="E101",
            )
        return kv
    if vka <= 0.0:
        raise ConfigError(f"vka must be > 0, got {vka}; provide a positive ratio.", code="E101")
    return K / vka


def _coverage_hint(label: str, param: ParamOptions | None) -> str:
    """One sentence on where to find the value a cell is missing: its map, support or section."""
    field = None if param is None else param.field
    if isinstance(field, RasterField):
        return f" Extend map {field.map!r} to the model extent, or fill its nodata pixels."
    if isinstance(field, Heterogeneous):
        return (
            f" Make support {field.field_spatial_id!r} cover the whole active domain, "
            "or check the values of the zones it covers."
        )
    return f" Set [flow.param.{label}] to a positive finite value."


def require_positive(
    values: np.ndarray, active: np.ndarray, label: str, param: ParamOptions | None
) -> None:
    """Refuse zero, negative, or non-finite values on any active cell."""
    invalid = active & ~(np.isfinite(values) & (values > 0.0))
    if not invalid.any():
        return
    raise SolverError(
        f"{label} is non-positive or non-finite on {int(invalid.sum())}/{int(active.sum())} "
        f"active cell(s).{_coverage_hint(label, param)}",
        code="E405",
    )


def require_positive_storage(
    sy: np.ndarray | None,
    ss: np.ndarray | None,
    *,
    active: np.ndarray,
    convertible: np.ndarray,
    steady: np.ndarray,
    params: Mapping[str, ParamOptions] | None = None,
) -> None:
    """Refuse a storage that a transient period reads and that is zero, negative or not finite.

    Without storage a transient equation loses its storage term, so the head jumps to the
    steady solution at each step. A convertible cell stores water by its specific yield Sy, a
    confined cell by its specific storage Ss, so each property is checked on its own
    cells; Ss = 0 on a convertible cell stays allowed (the Dupuit approximation). Nothing
    is checked when every period is steady. `active` and `convertible` broadcast against
    the `(nlay, n)` arrays. Arrays are `(nlay, n)`; `steady` holds one flag per period.
    """
    if np.all(np.asarray(steady, dtype=bool)):
        return
    active, convertible = np.asarray(active), np.asarray(convertible)
    for values, label, read in (
        (sy, "Sy", active & convertible),
        (ss, "Ss", active & ~convertible),
    ):
        if values is None:
            continue
        invalid = read & ~(np.isfinite(values) & (values > 0.0))
        if not invalid.any():
            continue
        layer, cell = (int(v) for v in np.argwhere(invalid)[0])
        raise SolverError(
            f"{label} is zero, negative or non finite on {int(invalid.sum())}/{int(read.sum())} "
            f"active {'convertible' if label == 'Sy' else 'confined'} cell(s) of a transient "
            f"period (first layer {layer + 1} cell {cell}: {float(values[layer, cell])}); "
            f"give {label} > 0, else the equation loses its storage term and the head jumps "
            "to the steady solution at each step."
            + _coverage_hint(label, None if params is None else params.get(label)),
            code="E405",
        )


def _zonal(
    pid: str,
    field: Heterogeneous,
    grid: Grid,
    supports: Mapping[str, Support],
    fractions: dict[str, ZoneFractions],
) -> tuple[np.ndarray, np.ndarray]:
    sid = field.field_spatial_id
    if sid not in supports:
        raise ConfigError(
            f"flow.param.{pid} reads support {sid!r}, missing from [domain.supports].", code="E101"
        )
    if sid not in fractions:
        fractions[sid] = zone_fractions(grid, supports[sid])
    shares, values = fractions[sid], zone_values(pid, field)
    if missing := [k for k in shares.keys if k not in values]:
        raise ConfigError(
            f"flow.param.{pid} has no value for zone(s) {', '.join(sorted(missing))} of {sid!r}.",
            code="E101",
        )
    zone_vec = np.array([values[k] for k in shares.keys], dtype=float)
    return shares.values @ zone_vec, shares.values.sum(axis=1) > 0.0


def _map_one(
    pid: str,
    param: ParamOptions,
    grid: Grid,
    interfaces: np.ndarray,
    supports: Mapping[str, Support],
    maps: Mapping[str, Raster],
    fractions: dict[str, ZoneFractions],
    read: dict[tuple[str, str], np.ndarray],
) -> np.ndarray:
    field, profile = param.field, param.field_vertical_profile or VerticalProfile()
    n, nlay = len(grid.cells), interfaces.shape[0] - 1
    covered, scale = None, 1.0
    if isinstance(field, Homogeneous):
        base = np.full(n, si_value(pid, field.value, field.unit))
    elif isinstance(field, Heterogeneous):
        base, covered = _zonal(pid, field, grid, supports, fractions)
    else:
        mean = field.mean or ("geometric" if pid in CONDUCTIVITY_IDS else "arithmetic")
        if field.map not in maps:
            raise ConfigError(
                f"flow.param.{pid} reads map {field.map!r}; declare it under [data.property_map].",
                code="E101",
            )
        key = (field.map, mean)
        if key not in read:
            read[key] = raster_cells(grid, maps[field.map], mean=mean, name=field.map)
        covered = np.isfinite(read[key])
        base = np.where(covered, read[key], 0.0)
        scale = float(to_si(1.0, _unit_token(field.unit), KINDS.get(pid, "fraction")))
    depths = None if profile.kind == "none" else layer_depths(profile, interfaces)
    layers = []
    for layer in range(nlay):
        values = base * scale
        if depths is not None:
            values = values * vertical_factor(profile, depths[layer])
        _bounded_cells(pid, values, covered, layer)
        layers.append(values)
    return np.vstack(layers)


def map_properties(
    params: Mapping[str, ParamOptions],
    param_list: list[str],
    grid: Grid,
    column: Column,
    *,
    supports: Mapping[str, Support] | None = None,
    maps: Mapping[str, Raster] | None = None,
    vka: float = 1.0,
) -> dict[str, np.ndarray]:
    """Map declared flow properties to `(nlay, n)` float64 SI arrays on `column` interfaces."""
    interfaces = np.vstack([np.asarray(column.ground)[None, :], np.asarray(column.botm)])
    fractions: dict[str, ZoneFractions] = {}
    read: dict[tuple[str, str], np.ndarray] = {}
    mapped = {
        pid: _map_one(
            pid, params[pid], grid, interfaces, supports or {}, maps or {}, fractions, read
        )
        for pid in PROPERTY_IDS
        if pid in param_list
    }
    if "K" not in mapped:
        raise ConfigError(
            "Missing hydraulic conductivity K; declare [flow.param.K] and list K in param_list.",
            code="E101",
        )
    active = np.asarray(column.idomain) > 0
    require_positive(mapped["K"], active, "K", params["K"])
    if "K22" in mapped:
        require_positive(mapped["K22"], active, "K22", params["K22"])
    out = {"K": mapped["K"], "K33": k33_of(mapped["K"], mapped.get("Kv"), float(vka))}
    zero = np.zeros_like(mapped["K"])
    out["Sy"], out["Ss"] = mapped.get("Sy", zero), mapped.get("Ss", zero.copy())
    out.update({pid: mapped[pid] for pid in K_TENSOR_IDS if pid in mapped})
    return out


def check_params(param_list: list[str], param: Mapping[str, ParamOptions]) -> list[str]:
    """Validate `[flow.param]` consistency, units, and physical bounds; return effective id list."""
    if not param_list and param:
        param_list = list(param)
    if len(set(param_list)) != len(param_list):
        raise ValueError("flow.param_list cannot contain duplicate parameter ids.")
    for pid in param:
        if pid in RETIRED_IDS:
            raise ValueError(
                f"flow.param.{pid} is retired; rename to flow.param.{RETIRED_IDS[pid]}."
            )
        if pid in NEVER_READ_IDS:
            raise ValueError(
                f"flow.param.{pid} is not read by solvers; use flow.param.{NEVER_READ_IDS[pid]}."
            )
    if missing := [p for p in param_list if p not in param]:
        raise ValueError(
            f"flow.param_list lists ids missing from flow.param: {', '.join(missing)}."
        )
    if extra := [p for p in param if p not in param_list]:
        raise ValueError(
            f"flow.param defines ids missing from flow.param_list: {', '.join(extra)}."
        )
    for pid, entry in param.items():
        field = entry.field
        if field.id not in (None, pid):
            raise ValueError(f"flow.param.{pid}.field.id must match {pid!r}, got {field.id!r}.")
        if isinstance(field, Homogeneous):
            si_value(pid, field.value, field.unit)
        elif isinstance(field, Heterogeneous) and field.values_source == "inline":
            zone_values(pid, field)
        elif isinstance(field, RasterField):
            to_si(1.0, _unit_token(field.unit), KINDS.get(pid, "fraction"))
    return param_list


def with_transient_storage(
    param_list: list[str], param: dict[str, ParamOptions]
) -> tuple[list[str], dict[str, ParamOptions]]:
    """Fill missing `Sy` and `Ss` with `TRANSIENT_DEFAULTS` for a transient flow with parameters."""
    added = {pid: d for pid, d in TRANSIENT_DEFAULTS.items() if pid not in param}
    if not param or not added:
        return param_list, param
    extra = {
        pid: ParamOptions(field=Homogeneous(unit=unit, value=value))
        for pid, (value, unit) in added.items()
    }
    return [*param_list, *added], {**param, **extra}


# -- options, traits and rules -----------------------------------------------------------


class Homogeneous(BaseModel):
    """[flow.param.<id>.field] uniform property value."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["homogeneous"] = "homogeneous"
    id: str | None = None
    unit: str = ""
    value: float | str | None = None

    @model_validator(mode="after")
    def _needs_a_value(self) -> Homogeneous:
        if self.value is None:
            raise ValueError("Homogeneous field requires 'value'.")
        return self


class Heterogeneous(BaseModel):
    """[flow.param.<id>.field] zonal property values mapped onto a `[domain.supports]` entry."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["heterogeneous"] = "heterogeneous"
    id: str | None = None
    unit: str = ""
    values_source: Literal["inline", "csv"] = "inline"
    values: dict[str, float | str] | None = None
    values_csv_file: Path | None = None
    csv_key_column: str = "zone_key"
    csv_value_column: str = "value"
    field_spatial_id: str | None = None

    @model_validator(mode="after")
    def _coherent(self) -> Heterogeneous:
        if self.values_source == "inline" and self.values is None:
            raise ValueError("field.values is required when values_source='inline'.")
        if self.values_source == "csv" and self.values_csv_file is None:
            raise ValueError("field.values_csv_file is required when values_source='csv'.")
        if (
            self.values_source == "csv" or self.values is not None
        ) and self.field_spatial_id is None:
            raise ValueError("field.field_spatial_id is required for heterogeneous mapping.")
        if self.values is not None and not self.values:
            raise ValueError("field.values cannot be empty.")
        if any(str(key).strip() == CATCHMENT for key in (self.values or {})):
            raise ValueError("Zone key 'catchment' is reserved for uniform parameters.")
        return self


class RasterField(BaseModel):
    """[flow.param.<id>.field] pixel-wise property read from `[data.property_map]`."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["raster"] = "raster"
    id: str | None = None
    unit: str = ""
    map: str
    mean: Literal["arithmetic", "geometric", "harmonic"] | None = None


def _kind_of(value) -> str | None:
    return value.get("kind", "homogeneous") if isinstance(value, dict) else value.kind


FieldOptions = Annotated[
    Annotated[Homogeneous, Tag("homogeneous")]
    | Annotated[Heterogeneous, Tag("heterogeneous")]
    | Annotated[RasterField, Tag("raster")],
    Discriminator(_kind_of),
]


class ParamOptions(BaseModel):
    """[flow.param.<id>] field distribution and optional vertical depth profile."""

    model_config = ConfigDict(extra="forbid")
    field: FieldOptions
    field_vertical_profile: VerticalProfile | None = None


def property_maps_match(flow, data) -> str | None:
    """Verify every raster parameter references a map declared in `[data.property_map]`."""
    declared = set() if data.property_map is None else {s.name for s in data.property_map.sources}
    readers = {
        p.field.map: pid for pid, p in flow.param.items() if isinstance(p.field, RasterField)
    }
    unknown = sorted(set(readers) - declared)
    if not unknown:
        return None
    sources = ", ".join(f"flow.param.{readers[m]}" for m in unknown)
    return (
        f"{sources} reads undeclared map(s) {unknown}; "
        f"add them under [[data.property_map.sources]] (declared: {sorted(declared) or 'none'})."
    )


def angle_without_depth_profile(flow) -> str | None:
    """Refuse a vertical depth profile on a K-tensor angle."""
    for pid, param in flow.param.items():
        profile = param.field_vertical_profile
        if pid.startswith("angle") and pid in K_TENSOR_IDS and profile and profile.kind != "none":
            return (
                f"flow.param.{pid} cannot use a vertical profile (would scale an angle); "
                "remove field_vertical_profile or assign angles per zone."
            )
    return None


def _profile_transmissivity_error_pct(
    profile: VerticalProfile, layers: Layers, depth_m: float
) -> float:
    """Relative error (per cent) of the layered transmissivity of an ungraded exponential profile.

    Each layer reads the profile at one depth of its own (`layer_depths`), so the layered
    transmissivity is sum f(z_k) b_k. The exact one is the integral of
    f(z) = max(exp(-z / zc), m) over the column of depth D = `depth_m`, that is
    zc (1 - exp(-zf / zc)) + m (D - zf), where zf = min(D, -zc ln m) is the depth at which
    the floor m takes over (zf = D without a floor).
    """
    depth = float(depth_m)
    shares = np.concatenate(([0.0], layer_proportions(layers)))
    interfaces = (depth * (1.0 - shares)).reshape(-1, 1)  # ground at `depth`, base at 0 m
    thickness = interfaces[:-1] - interfaces[1:]  # interfaces descend from ground to base
    factors = vertical_factor(profile, layer_depths(profile, interfaces))
    zc, floor = float(profile.characteristic_depth), float(profile.min_factor or 0.0)
    floor_depth = depth if floor == 0.0 else min(depth, -zc * math.log(floor))
    exact = -zc * math.expm1(-floor_depth / zc) + floor * (depth - floor_depth)
    return 100.0 * (float(np.sum(factors * thickness)) - exact) / exact


def warn_a_k_profile_on_few_layers(flow, domain) -> None:
    """Warn (never refuse) when a vertical K profile is resolved by fewer than 5 layers.

    A layer reads K at one depth of its own, so on few layers the layered transmissivity
    sum K(z_k) b_k departs from the integral of K over the column. The warning gives the
    error in per cent over the full column only when the configuration fixes it, that is
    an ungraded exponential profile, a constant aquifer thickness and layers that are
    shares of it. Otherwise the column of each cell or the law is not known here, and the
    warning carries no number. A one-layer solver gets the same warning, since it reads one
    K per column.
    """
    param = next((p for pid, p in (flow.param or {}).items() if pid.lower() == "k"), None)
    profile = param.field_vertical_profile if param is not None else None
    nlay = domain.layers.layer_count
    if profile is None or profile.kind == "none" or nlay >= MIN_PROFILE_LAYERS:
        return
    if (
        profile.kind == "exponential"
        and profile.characteristic_depth_high is None
        and isinstance(domain.depth_model, ConstantThickness)
        and domain.layers.genmtd_lay != "surfaces"
    ):
        depth = float(domain.depth_model.thickness)
        error = _profile_transmissivity_error_pct(profile, domain.layers, depth)
        detail = (
            f"the layered transmissivity is off by {error:+.1f} % against the integral of "
            f"the profile over the full {depth:.0f} m column"
        )
    else:
        detail = (
            "the layered transmissivity can depart strongly from the integral of the profile "
            "over the column"
        )
    warnings.warn(
        f"flow.param.K has a vertical profile and [domain.layers] builds {nlay} layer(s), "
        f"fewer than {MIN_PROFILE_LAYERS}: {detail}. Use at least {MIN_PROFILE_LAYERS} layers.",
        UserWarning,
        stacklevel=2,
    )
    return None


TRAITS = {
    "k_tensor": ("flow.param", lambda param: any(pid in param for pid in K_TENSOR_IDS)),
    "properties": ("flow", lambda flow: "param" in flow.model_fields_set and bool(flow.param)),
}

RULES = {
    "refuse_property_maps_that_do_not_match": (("flow", "data"), property_maps_match),
    "refuse_an_angle_with_a_depth_profile": (("flow",), angle_without_depth_profile),
    "warn_a_k_profile_on_few_layers": (("flow", "domain"), warn_a_k_profile_on_few_layers),
}
