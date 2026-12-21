"""Hydraulic properties of the aquifer, [flow.param]: K, Kv, Sy, Ss and the K tensor.

`[flow.param.<id>.field]` gives one property as one value everywhere, one value per zone of a
support, or one value per pixel of a map. `[flow.param.<id>.field_vertical_profile]` scales it
with the depth of each layer. `map_properties` turns them into (nlay, n) arrays in SI units,
evaluated on the interfaces of the column (the ground, then the layer bottoms, never the top
a solver raises).
"""

from __future__ import annotations

import csv
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Discriminator, Field, Tag, model_validator

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Grid
from hydromodpy.model.column import Column
from hydromodpy.model.profile import VerticalProfile, layer_depths, vertical_factor
from hydromodpy.model.raster import raster_cells
from hydromodpy.model.supports import Support, ZoneFractions, zone_fractions
from hydromodpy.terrain.dem import Raster
from hydromodpy.units import parse, to_si

PROPERTY_IDS = ("K", "Kv", "Sy", "Ss", "K22", "angle1", "angle2", "angle3")
"""The properties a solver reads, in the order they are mapped."""

K_TENSOR_IDS = ("K22", "angle1", "angle2", "angle3")
"""The part of the K tensor past K and Kv."""

CONDUCTIVITY_IDS = ("K", "Kv", "K22")
"""The properties whose block mean is geometric by default, the others add up."""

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
"""Unit kind of each property, read by units.to_si. An angle is a bare number in degrees."""

BOUNDS = {
    "K": ("hydraulic conductivity", 1e-14, 1e2, "m/s"),
    "Kv": ("vertical hydraulic conductivity", 1e-14, 1e2, "m/s"),
    "K22": ("hydraulic conductivity along the second axis", 1e-14, 1e2, "m/s"),
    "Sy": ("specific yield", 1e-6, 1.0, "-"),
    "Ss": ("specific storage", 1e-12, 1e-3, "1/m"),
    "angle1": ("turn of the first K axis from east towards north in degrees", -360.0, 360.0, "-"),
    "angle2": ("rise of the first K axis above the horizontal in degrees", -90.0, 90.0, "-"),
    "angle3": ("rotation of the K tensor in degrees", -360.0, 360.0, "-"),
}
"""Physical range of each property in SI: label, lowest, highest, unit."""

TRANSIENT_DEFAULTS = {"Sy": (0.05, "-"), "Ss": (1e-5, "1/m")}
"""The storage a transient run cannot go without: its value and unit when none is declared."""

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
"""Spellings a pre-release of the v2 read as one of the ids above. A file is refused."""

NEVER_READ_IDS = {"Kz": "Kv", "Kx": "K", "Ky": "K22"}
"""Ids no solver of the v2 ever read, with the id that does the job. A file is refused."""

OUTPUT_NAMES = {
    "K": "K",
    "Kv": "K33",
    "K22": "K22",
    "Sy": "Sy",
    "Ss": "Ss",
    "angle1": "angle1",
    "angle2": "angle2",
    "angle3": "angle3",
}
"""The key a property takes in the mapped arrays."""

OVERRIDE_ALIASES = {
    "hk": "K",
    "kv": "Kv",
    "sy": "Sy",
    "ss": "Ss",
    "k22": "K22",
    **{pid: pid for pid in PROPERTY_IDS},
}
"""Every name a runtime override may carry: its id and its solver output name."""


# -- options ------------------------------------------------------------------------------


class Homogeneous(BaseModel):
    """[flow.param.<id>.field] one value everywhere."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["homogeneous"] = "homogeneous"
    id: str | None = Field(None, description="Property id, the key of the table when unset.")
    unit: str = Field("", description="Unit of `value`, SI when empty or '-'.")
    value: float | str | None = Field(
        None, description="Value in `unit`, or a text such as '1e-5 m/s'."
    )

    @model_validator(mode="after")
    def _needs_a_value(self) -> Homogeneous:
        if self.value is None:
            raise ValueError("Homogeneous field requires 'value'")
        return self


class Heterogeneous(BaseModel):
    """[flow.param.<id>.field] one value per zone of a support of [domain.supports]."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["heterogeneous"] = "heterogeneous"
    id: str | None = Field(None, description="Property id, the key of the table when unset.")
    unit: str = Field("", description="Unit of the values, SI when empty or '-'.")
    values_source: Literal["inline", "csv"] = Field(
        "inline", description="Where the values are: `values`, or the file `values_csv_file`."
    )
    values: dict[str, float | str] | None = Field(None, description="Value of each zone key.")
    values_csv_file: Path | None = Field(None, description="CSV file of zone keys and values.")
    csv_key_column: str = Field("zone_key", description="CSV column of the zone keys.")
    csv_value_column: str = Field("value", description="CSV column of the values.")
    field_spatial_id: str | None = Field(
        None, description="Id of the support in [domain.supports]."
    )

    @model_validator(mode="after")
    def _coherent(self) -> Heterogeneous:
        if self.values_source == "inline" and self.values is None:
            raise ValueError("field.values is required when values_source='inline'")
        if self.values_source == "csv" and self.values_csv_file is None:
            raise ValueError("field.values_csv_file is required when values_source='csv'")
        if self.values_source == "csv" or self.values is not None:
            if self.field_spatial_id is None:
                raise ValueError("field.field_spatial_id is required for heterogeneous mapping")
        if self.values is not None and not self.values:
            raise ValueError("field.values cannot be empty")
        for key in self.values or {}:
            if str(key).strip() == "catchment":
                raise ValueError(
                    "field.values: 'catchment' cannot name a zone: a run stores a uniform "
                    "parameter under this word, so the zone would read as the value of the "
                    'whole model. Name the zone after what it holds, such as "core" or "hillslope".'
                )
        return self


class RasterField(BaseModel):
    """[flow.param.<id>.field] one value per pixel of a map of [data.property_map]."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["raster"] = "raster"
    id: str | None = Field(None, description="Property id, the key of the table when unset.")
    unit: str = Field("", description="Unit of the values of the map, SI when empty or '-'.")
    map: str = Field(description="Name of the raster under [[data.property_map.sources]].")
    mean: Literal["arithmetic", "geometric", "harmonic"] | None = Field(
        None,
        description="How the pixels of a cell make its value. Geometric for a conductivity, "
        "arithmetic for the others.",
    )


def _kind_of(value) -> str | None:
    return (
        value.get("kind", "homogeneous")
        if isinstance(value, dict)
        else getattr(value, "kind", None)
    )


FieldOptions = Annotated[
    Annotated[Homogeneous, Tag("homogeneous")]
    | Annotated[Heterogeneous, Tag("heterogeneous")]
    | Annotated[RasterField, Tag("raster")],
    Discriminator(_kind_of),
]


class ParamOptions(BaseModel):
    """[flow.param.<id>] one property: its field and its vertical profile."""

    model_config = ConfigDict(extra="forbid")
    field: FieldOptions
    field_vertical_profile: VerticalProfile | None = Field(
        None, description="Factor of the depth of each layer, none when unset."
    )


# -- values in SI -------------------------------------------------------------------------


def _bounded(pid: str, value: float, where: str | None = None) -> float:
    """Refuse a value outside the physical range of its property."""
    if pid in BOUNDS:
        label, low, high, unit = BOUNDS[pid]
        if not low <= value <= high:
            place = "" if where is None else f" in {where}"
            raise ValueError(
                f"{label} (id='{pid}'){place} value {value} outside [{low}, {high}] {unit}"
            )
    return value


def _unit_token(unit: str | None) -> str | None:
    if unit is None:
        return None
    return unit.strip() or None


def si_value(pid: str, raw: float | str, unit: str, where: str | None = None) -> float:
    """A value or a text such as '1e-5 m/s' as SI, inside the physical range of `pid`."""
    kind = KINDS.get(pid, "fraction")
    unit = _unit_token(unit)
    number, inline = parse(raw) if isinstance(raw, str) else (float(raw), "")
    inline = _unit_token(inline) or ""
    if inline and unit and float(to_si(1.0, inline, kind)) != float(to_si(1.0, unit, kind)):
        raise ValueError(f"{pid}.value mixes conflicting units: '{inline}' and '{unit}'.")
    return _bounded(pid, float(to_si(number, inline or unit or None, kind)), where)


def zone_values(pid: str, field: Heterogeneous) -> dict[str, float]:
    """The SI value of each zone key, from `values` or from the CSV file."""
    if field.values_source == "inline":
        raw = field.values
    else:
        with Path(field.values_csv_file).open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        for column in (field.csv_key_column, field.csv_value_column):
            if not rows or column not in rows[0]:
                raise ConfigError(
                    f"flow.param.{pid}: the file {field.values_csv_file} has no column "
                    f"'{column}'. Check csv_key_column and csv_value_column",
                    code="E101",
                )
        raw = {r[field.csv_key_column].strip(): r[field.csv_value_column] for r in rows}
    return {str(k): si_value(pid, v, field.unit, f"zone {k!r}") for k, v in raw.items()}


def check_params(param_list: list[str], param: Mapping[str, ParamOptions]) -> list[str]:
    """Refuse a `[flow.param]` that does not hold together. Returns the effective id list.

    An empty `param_list` with declared tables reads the table keys as the list (the v2
    rule). Otherwise the ids of `param_list` and of the tables must be the same set, an id
    is not a retired spelling and agrees with the `id` written in its field, and every
    value is a number in its unit and its physical range. Raises ValueError.
    """
    if not param_list and param:
        param_list = list(param)
    if len(set(param_list)) != len(param_list):
        raise ValueError("flow.param_list cannot contain duplicate parameter ids")
    for pid in param:
        if pid in RETIRED_IDS:
            raise ValueError(
                f"flow.param.{pid} is now flow.param.{RETIRED_IDS[pid]}. Rename the table"
            )
        if pid in NEVER_READ_IDS:
            raise ValueError(
                f"flow.param.{pid} has never been read by a solver, so the runs of this file "
                f"did not use it. Write flow.param.{NEVER_READ_IDS[pid]} to set it, or remove "
                "the table."
            )
    if missing := [p for p in param_list if p not in param]:
        raise ValueError(
            f"flow.param_list declares ids without payload in flow.param: {', '.join(missing)}"
        )
    if extra := [p for p in param if p not in param_list]:
        raise ValueError(
            f"flow.param contains ids not declared in flow.param_list: {', '.join(extra)}"
        )
    for pid, entry in param.items():
        field = entry.field
        if field.id not in (None, pid):
            raise ValueError(
                f"flow.param.{pid}.field.id must match section key '{pid}', got '{field.id}'"
            )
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
    """Add Sy and Ss to a transient flow that declares parameters but not them.

    A flow with no parameter at all is left alone. Each missing one becomes a homogeneous
    field of `TRANSIENT_DEFAULTS`, listed after the declared ids.
    """
    added = {pid: d for pid, d in TRANSIENT_DEFAULTS.items() if pid not in param}
    if not param or not added:
        return param_list, param
    extra = {
        pid: ParamOptions(field=Homogeneous(unit=unit, value=value))
        for pid, (value, unit) in added.items()
    }
    return [*param_list, *added], {**param, **extra}


# -- mapping on the cells -------------------------------------------------------------------


def _bounded_cells(pid: str, values: np.ndarray, covered, layer: int) -> None:
    """Refuse cell values outside the range of `pid`, on the cells a zone or a map covers."""
    if pid not in BOUNDS:
        return
    label, low, high, unit = BOUNDS[pid]
    outside = ~((values >= low) & (values <= high))
    if covered is not None:
        outside &= covered
    if outside.any():
        first = int(np.flatnonzero(outside)[0])
        raise ConfigError(
            f"{label} (id='{pid}') in the mesh cells of layer {layer + 1}: "
            f"{int(outside.sum())} of {values.size} value(s) outside [{low}, {high}] {unit}, "
            f"the first at index {first}: {values[first]}. Check the value, its unit and its "
            "vertical profile",
            code="E101",
        )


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
    """One property as (nlay, n) values: the field, then the factor of each layer depth."""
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
                f"flow.param.{pid} reads the map '{field.map}', and none was loaded. Declare it "
                "under [[data.property_map.sources]]",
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


def _zonal(
    pid: str,
    field: Heterogeneous,
    grid: Grid,
    supports: Mapping[str, Support],
    fractions: dict[str, ZoneFractions],
) -> tuple[np.ndarray, np.ndarray]:
    """The zone-weighted value of each cell, summed in the order of the zones of the support."""
    if field.field_spatial_id not in supports:
        raise ConfigError(
            f"Heterogeneous flow.param.{pid} reads the support '{field.field_spatial_id}', and "
            "none was built. Declare [domain.supports.<id>] with that id",
            code="E101",
        )
    sid = field.field_spatial_id
    if sid not in fractions:
        fractions[sid] = zone_fractions(grid, supports[sid])
    shares, values = fractions[sid], zone_values(pid, field)
    if missing := [k for k in shares.keys if k not in values]:
        raise ConfigError(
            f"Field parameter '{pid}' has no value for zone key(s) {', '.join(sorted(missing))} "
            f"of spatial support '{sid}'. Add these keys to the parameter's value table "
            "('values' or the file named by 'values_csv_file').",
            code="E101",
        )
    weighted = coverage = None
    for column, key in enumerate(shares.keys):
        share = shares.values[:, column]
        term = share * values[key]
        weighted = term if weighted is None else weighted + term
        coverage = share if coverage is None else coverage + share
    return weighted, coverage > 0.0


def require_positive(
    values: np.ndarray, active: np.ndarray, label: str, param: ParamOptions | None
) -> None:
    """Refuse a value that is zero, negative or not finite on an active cell."""
    invalid = active & ~(np.isfinite(values) & (values > 0.0))
    if not invalid.any():
        return
    field = None if param is None else param.field
    if isinstance(field, RasterField):
        hint = (
            f" {label} is read from the map '{field.map}'. A cell the map gives no value holds 0, "
            "so the map does not cover the whole active domain. Extend the map or fill its nodata"
        )
    elif isinstance(field, Heterogeneous):
        hint = (
            f" {label} is heterogeneous on spatial support '{field.field_spatial_id}'. A cell no "
            "zone covers gets no value, so the support does not cover the whole active domain. "
            "Make the support cover the model extent"
        )
    else:
        hint = f" Check the value given to {label} in [flow.param]"
    raise SolverError(
        f"{label} is zero, negative or not finite on {int(invalid.sum())} of {int(active.sum())} "
        f"active cell(s) ({int((invalid & (values == 0.0)).sum())} zero, "
        f"{int((invalid & ~np.isfinite(values)).sum())} not finite).{hint}",
        code="E405",
    )


def require_positive_storage(
    sy: np.ndarray, ss: np.ndarray, active: np.ndarray, convertible: np.ndarray
) -> None:
    """Refuse Sy on the convertible cells and Ss on the confined ones a transient period reads.

    Call it only when a period is transient. `convertible` is True where the cell stores
    water by its specific yield. Ss = 0 on a convertible cell stays allowed.
    """
    for label, values, read, role in (
        ("Sy", sy, active & convertible, "convertible cell stores water by its specific yield"),
        ("Ss", ss, active & ~convertible, "confined cell stores water by its specific storage"),
    ):
        invalid = read & ~(np.isfinite(values) & (values > 0.0))
        if invalid.any():
            layers = ", ".join(
                f"layer {i + 1}: {int(c)}" for i, c in enumerate(invalid.sum(axis=1)) if c
            )
            raise SolverError(
                f"{label} is zero, negative or not finite on {int(invalid.sum())} of "
                f"{int(read.sum())} active cell(s) that a transient period reads ({layers}). A "
                f"{role}, so {label} must be positive there. Check [flow.param.{label}]",
                code="E405",
            )


def k33_of(K: np.ndarray, kv: np.ndarray | None, vka: float) -> np.ndarray:
    """The vertical conductivity: the Kv field, else K divided by the anisotropy ratio."""
    if kv is not None:
        if vka != 1.0:
            raise ConfigError(
                f"a per-cell Kv field and a non-unit vertical anisotropy ratio vka={vka} both "
                "set the vertical conductivity. Provide one or the other",
                code="E101",
            )
        return kv
    if vka <= 0.0:
        raise ConfigError(f"vka must be > 0, got {vka}. Write a positive ratio", code="E101")
    return K / vka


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
    """K, K33, Sy and Ss as (nlay, n) float64 arrays in SI, then K22 and the angles if declared.

    `column` gives the interfaces (the ground, then the layer bottoms) and the active cells.
    K33 is the Kv field or K / `vka`. A property of the storage that is not declared is 0.0
    (add the transient storage with `with_transient_storage` before). K and K22 are refused
    where they are not positive on an active cell. A Boussinesq solver passes a column with
    a zero ground and a zero bottom, so each cell reads the profile at depth zero.
    """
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
            "Cannot map Hydraulic conductivity: missing flow parameter K. Declare [flow.param.K] "
            "and list K in flow.param_list",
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


def overrides(
    props: Mapping[str, np.ndarray], given: Mapping[str, object]
) -> dict[str, np.ndarray]:
    """`props` with the arrays of `given` set: a scalar, one value per cell, or (nlay, n).

    A name is a property id. Kv sets K33. The storage is not checked against its range, since
    a steady run does not read it. Raises ValueError for a name that sets no property or an
    array of another size.
    """
    if unknown := sorted(str(k) for k in given if k not in OVERRIDE_ALIASES):
        raise ValueError(
            f"Runtime property override(s) {', '.join(unknown)} name no flow property. "
            f"An override sets one of {', '.join(PROPERTY_IDS)}."
        )
    nlay, n = props["K"].shape
    out = dict(props)
    for name, raw in given.items():
        pid = OVERRIDE_ALIASES[str(name)]
        flat = np.asarray(raw, dtype=float).reshape(-1)
        if flat.size not in (1, n, nlay * n):
            raise ValueError(
                "Hydraulic runtime override has incompatible size. "
                f"Expected scalar, surface size {n}, or full size {nlay * n}; "
                f"got shape {np.shape(raw)}."
            )
        if pid not in ("Sy", "Ss"):
            for value in (flat if flat.size == 1 else flat.reshape(-1, n)).reshape(-1):
                _bounded(pid, float(value), "the runtime override")
        values = np.broadcast_to(flat, (nlay, n)) if flat.size in (1, n) else flat.reshape(nlay, n)
        out[OUTPUT_NAMES.get(pid, pid)] = np.array(values, dtype=float)
    return out


# -- traits and rules ---------------------------------------------------------------------------


def has_k_tensor(param: Mapping[str, ParamOptions]) -> bool:
    """The flow sets K22 or an angle of the K tensor."""
    return any(pid in param for pid in K_TENSOR_IDS)


def has_properties(flow) -> bool:
    """The file writes `[flow.param]`. The orchestrator also counts `[domain.depth_model]`."""
    return "param" in flow.model_fields_set and bool(flow.param)


def property_maps_match(flow, data) -> str | None:
    """A raster parameter reads a map that `[data.property_map]` does not declare."""
    section = getattr(data, "property_map", None)
    declared = set() if section is None else {s.name for s in section.sources}
    readers = {
        p.field.map: pid for pid, p in flow.param.items() if isinstance(p.field, RasterField)
    }
    unknown = sorted(set(readers) - declared)
    if not unknown:
        return None
    return (
        f"{', '.join(f'flow.param.{readers[m]}' for m in unknown)} reads the map(s) {unknown}, "
        f"and [data.property_map] declares {sorted(declared) or 'none'}. Add one "
        "[[data.property_map.sources]] entry per name, with its raster"
    )


def angle_without_depth_profile(flow) -> str | None:
    """An angle of the K tensor with a depth profile, which would scale a direction."""
    for pid, param in flow.param.items():
        profile = param.field_vertical_profile
        if pid.startswith("angle") and pid in K_TENSOR_IDS and profile and profile.kind != "none":
            return (
                f"flow.param.{pid} has a vertical profile, which would scale the angle with "
                f"depth. Remove [flow.param.{pid}.field_vertical_profile], and give the angle "
                "per zone instead"
            )
    return None


def coarse_conductivity_profile(flow, domain) -> str | None:
    """Always None: a warning, not a refusal, which the orchestrator says through the log.

    It fires when flow.param.K has a vertical profile and [domain.layers] builds fewer than
    five layers. The text is in the report of the lot.
    """
    return None


TRAITS = {
    "k_tensor": ("flow.param", has_k_tensor),
    "properties": ("flow", has_properties),
}
RULES = {
    "refuse_property_maps_that_do_not_match": (("flow", "data"), property_maps_match),
    "refuse_an_angle_with_a_depth_profile": (("flow",), angle_without_depth_profile),
    "coarse_conductivity_profile": (("flow", "domain"), coarse_conductivity_profile),
}
