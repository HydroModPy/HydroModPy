"""Hydraulic aquifer properties: K, Kv (K33), Sy, Ss, and full K tensor (K22, angles).

Each property of `[model]` is mapped to `(nlay, n)` SI arrays from a uniform
value, a zonal support (area-weighted arithmetic mean sum_z f_{i,z} v_z), or a property raster
(geometric mean for conductivities following Matheron 1967, arithmetic otherwise). An optional
`VerticalProfile` scales each layer by f(z) at depth z (m) below ground (exponential decay or
tabulated). Vertical conductivity is K33 = Kv when declared, else K / K_over_Kv. Units: K, K22, K33
in m/s; Sy dimensionless; Ss in 1/m; angles in degrees.
"""

from __future__ import annotations

import csv
import math
import warnings
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import Field, model_validator

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.grid import Grid
from hydromodpy.model.column import DEFAULT_THICKNESS_M, Column
from hydromodpy.model.layers import Layers, layer_proportions
from hydromodpy.model.profile import VerticalProfile, layer_depths, vertical_factor
from hydromodpy.model.raster import raster_cells
from hydromodpy.model.supports import Support, ZoneFractions, zone_fractions
from hydromodpy.options import Options
from hydromodpy.terrain.dem import Raster
from hydromodpy.units import parse, to_si

PROPERTY_IDS = ("K", "Kv", "Sy", "Ss", "K22", "angle1", "angle2", "angle3")
K_TENSOR_IDS = ("K22", "angle1", "angle2", "angle3")
CATCHMENT = "catchment"
"""Zone name of a value that holds on the whole catchment."""

CONDUCTIVITY_IDS = ("K", "Kv", "K22")
TRANSIENT_DEFAULTS = {"Sy": 0.05, "Ss": 1e-5}
"""Storage of a transient model that gives none: a weathered bedrock, Sy in -, Ss in 1/m."""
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


def si_value(
    pid: str, raw: float | str, unit: str | None = None, where: str | None = None
) -> float:
    """A value of a property in SI, a number or a text such as `'1e-5 m/s'`, within its bounds."""
    kind = KINDS[pid]
    number, inline = parse(raw) if isinstance(raw, str) else (float(raw), "")
    if inline and unit:
        raise ValueError(f"{pid} gives the unit of {raw!r} twice, keep it in the text")
    return _bounded(pid, float(to_si(number, inline or unit, kind)), where)


def zone_values(pid: str, field: PropertyValue, folder: Path = Path(".")) -> dict[str, float]:
    """The SI value of each zone, from `values` or from the table `path` of the project `folder`."""
    raw = field.values
    if raw is None:
        table = folder / field.path
        if not table.is_file():
            raise ConfigError(f"[model.{pid}] has no file {table}, check path", code="E101")
        with table.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        for column in (field.key_column, field.value_column):
            if not rows or column not in rows[0]:
                raise ConfigError(
                    f"[model.{pid}] the file {field.path} has no column {column!r}, name its columns",
                    code="E101",
                )
        raw = {r[field.key_column].strip(): r[field.value_column] for r in rows}
    return {str(k): si_value(pid, v, field.unit, f"zone {k!r}") for k, v in raw.items()}


def declared_values(
    properties: Mapping[str, PropertyValue], folder: Path = Path(".")
) -> dict[str, dict[str, float]]:
    """The value the user declared for each property, `{property: {zone: SI value}}`.

    It is the value before the vertical profile, so a decay with depth does not change it. A
    uniform property has one zone, the catchment. A property read from a map has no single
    value, so its value is NaN.
    """
    declared = {}
    for pid, field in properties.items():
        if field.zones is not None:
            zones = zone_values(pid, field, folder)
        else:
            value = float("nan") if field.map is not None else si_value(pid, field.value)
            zones = {CATCHMENT: value}
        declared[pid] = {zone: value * field.factor for zone, value in zones.items()}
    return declared


def k33_of(K: np.ndarray, K33: np.ndarray | None, K_over_Kv: float) -> np.ndarray:
    """Vertical conductivity (m/s): the declared field, else `K / K_over_Kv`."""
    return K / K_over_Kv if K33 is None else K33


def _coverage_hint(label: str, field: PropertyValue | None) -> str:
    """One sentence on where to find the value a cell is missing: its map, zones or key."""
    if field is not None and field.map is not None:
        return f" Extend map {field.map!r} to the model extent, or fill its nodata pixels."
    if field is not None and field.zones is not None:
        return (
            f" Make the zones {field.zones!r} cover the whole active domain, "
            "or check the values of the zones."
        )
    return f" Set [model] {label} to a positive value."


def require_positive(
    values: np.ndarray, active: np.ndarray, label: str, field: PropertyValue | None
) -> None:
    """Refuse zero, negative, or non-finite values on any active cell."""
    invalid = active & ~(np.isfinite(values) & (values > 0.0))
    if not invalid.any():
        return
    raise SolverError(
        f"{label} is non-positive or non-finite on {int(invalid.sum())}/{int(active.sum())} "
        f"active cell(s).{_coverage_hint(label, field)}",
        code="E405",
    )


def require_positive_storage(
    sy: np.ndarray | None,
    ss: np.ndarray | None,
    *,
    active: np.ndarray,
    convertible: np.ndarray,
    steady: np.ndarray,
    properties: Mapping[str, PropertyValue] | None = None,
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
            + _coverage_hint(label, (properties or {}).get(label)),
            code="E405",
        )


def _zonal(
    pid: str,
    field: PropertyValue,
    grid: Grid,
    supports: Mapping[str, Support],
    fractions: dict[str, ZoneFractions],
    folder: Path,
) -> tuple[np.ndarray, np.ndarray]:
    sid = field.zones
    if sid not in supports:
        raise ConfigError(
            f"[model.{pid}] reads the zones {sid!r}, write [model.zones.{sid}] or load [data.{sid}]",
            code="E101",
        )
    if sid not in fractions:
        fractions[sid] = zone_fractions(grid, supports[sid])
    shares, values = fractions[sid], zone_values(pid, field, folder)
    if missing := [k for k in shares.keys if k not in values]:
        raise ConfigError(
            f"[model.{pid}] has no value for the zones {', '.join(sorted(missing))} of {sid!r}, add them",
            code="E101",
        )
    zone_vec = np.array([values[k] for k in shares.keys], dtype=float)
    return shares.values @ zone_vec, shares.values.sum(axis=1) > 0.0


def _map_one(
    pid: str,
    field: PropertyValue,
    grid: Grid,
    interfaces: np.ndarray,
    supports: Mapping[str, Support],
    maps: Mapping[str, Raster],
    fractions: dict[str, ZoneFractions],
    read: dict[tuple[str, str], np.ndarray],
    folder: Path,
) -> np.ndarray:
    n, nlay = len(grid.cells), interfaces.shape[0] - 1
    covered, scale = None, 1.0
    if field.map is not None:
        mean = field.mean or ("geometric" if pid in CONDUCTIVITY_IDS else "arithmetic")
        if field.map not in maps:
            raise ConfigError(
                f"[model.{pid}] reads the map {field.map!r}, declare it under [data.maps]",
                code="E101",
            )
        key = (field.map, mean)
        if key not in read:
            read[key] = raster_cells(grid, maps[field.map], mean=mean, name=field.map)
        covered = np.isfinite(read[key])
        base = np.where(covered, read[key], 0.0)
        scale = float(to_si(1.0, field.unit, KINDS[pid]))
    elif field.zones is not None:
        base, covered = _zonal(pid, field, grid, supports, fractions, folder)
    else:
        base = np.full(n, si_value(pid, field.value))
    profile = field.profile
    depths = None if profile is None else layer_depths(profile, interfaces)
    layers = []
    for layer in range(nlay):
        values = base * scale * field.factor
        if depths is not None:
            values = values * vertical_factor(profile, depths[layer])
        _bounded_cells(pid, values, covered, layer)
        layers.append(values)
    return np.vstack(layers)


def map_properties(
    properties: Mapping[str, PropertyValue],
    grid: Grid,
    column: Column,
    *,
    supports: Mapping[str, Support] | None = None,
    maps: Mapping[str, Raster] | None = None,
    folder: Path = Path("."),
) -> dict[str, np.ndarray]:
    """Map the declared properties to `(nlay, n)` float64 SI arrays on `column` interfaces."""
    interfaces = np.vstack([np.asarray(column.ground)[None, :], np.asarray(column.botm)])
    fractions: dict[str, ZoneFractions] = {}
    read: dict[tuple[str, str], np.ndarray] = {}
    mapped = {
        pid: _map_one(
            pid, field, grid, interfaces, supports or {}, maps or {}, fractions, read, folder
        )
        for pid, field in properties.items()
    }
    active = np.asarray(column.idomain) > 0
    require_positive(mapped["K"], active, "K", properties["K"])
    for pid in ("Kv", "K22"):
        if pid in mapped:
            require_positive(mapped[pid], active, pid, properties[pid])
    out = {"K": mapped["K"], "K33": mapped.get("Kv")}
    zero = np.zeros_like(mapped["K"])
    out["Sy"], out["Ss"] = mapped.get("Sy", zero), mapped.get("Ss", zero.copy())
    out.update({pid: mapped[pid] for pid in K_TENSOR_IDS if pid in mapped})
    return out


def properties_of(options: PropertyOptions, *, transient: bool) -> dict[str, PropertyValue]:
    """The properties the user declared, with the default storage of a transient model."""
    found = {pid: getattr(options, pid) for pid in PROPERTY_IDS}
    found = {pid: field for pid, field in found.items() if field is not None}
    if found and transient:
        for pid, value in TRANSIENT_DEFAULTS.items():
            found.setdefault(pid, PropertyValue(value=value))
    return found


# -- options, traits and rules -----------------------------------------------------------


class PropertyValue(Options):
    """One property of [model]: a uniform value, a map, or a value per zone, with an optional profile."""

    shorthand = "value"
    choices = (
        {
            "value": (),
            "map": ("unit", "mean"),
            "zones": ("unit", "values", "path", "key_column", "value_column"),
        },
        {"values": (), "path": ("key_column", "value_column")},
    )

    value: float | str | None = Field(
        None, description="Uniform value, SI or a text with its unit."
    )
    map: str | None = Field(None, description="Name of a map of [data.maps].")
    mean: Literal["arithmetic", "geometric", "harmonic"] | None = Field(
        None, description="Mean of the pixels of a cell. Unset: geometric for K, else arithmetic."
    )
    zones: str | None = Field(None, description='An entry of [model.zones], or "geology".')
    values: dict[str, float | str] | None = Field(None, min_length=1, description="Value per zone.")
    path: Path | None = Field(None, description="CSV table with a value per zone.")
    key_column: str = Field("zone", description="Column of the zone names in the table.")
    value_column: str = Field("value", description="Column of the values in the table.")
    unit: str | None = Field(None, description="Unit of the map, the zone values or the table.")
    factor: float = Field(
        1.0, gt=0, description="Multiplies the value, the map or the zones: one number to fit."
    )
    profile: VerticalProfile | None = Field(None, description="Factor of the depth.")

    @model_validator(mode="after")
    def _complete(self) -> PropertyValue:
        if self.value is None and self.map is None and self.zones is None:
            raise ValueError("write a value, a map, or zones with their values")
        if (self.values is not None or self.path is not None) != (self.zones is not None):
            raise ValueError("zones go with their values, or with the path of a table")
        if self.value is not None and self.unit is not None:
            raise ValueError('write the unit in the value, "5e-5 m/s"')
        if CATCHMENT in (self.values or {}):
            raise ValueError(f"{CATCHMENT!r} names a uniform value, give the zone another name")
        return self


class PropertyOptions(Options):
    """The keys of [model] that give the hydraulic properties of the aquifer."""

    choices = ({"Kv": (), "K_over_Kv": ()},)

    K: PropertyValue | None = Field(None, description="Horizontal hydraulic conductivity, m/s.")
    Kv: PropertyValue | None = Field(None, description="Vertical hydraulic conductivity, m/s.")
    K_over_Kv: float | None = Field(None, gt=0, description="Ratio K / Kv, 1 when neither is set.")
    Sy: PropertyValue | None = Field(None, description="Specific yield, 0.05 in a transient run.")
    Ss: PropertyValue | None = Field(
        None, description="Specific storage, 1/m, 1e-5 in a transient run."
    )
    K22: PropertyValue | None = Field(None, description="Conductivity on the second axis, m/s.")
    angle1: PropertyValue | None = Field(None, description="Azimuth of the first axis, degrees.")
    angle2: PropertyValue | None = Field(None, description="Dip of the first axis, degrees.")
    angle3: PropertyValue | None = Field(
        None, description="Rotation around the first axis, degrees."
    )

    @model_validator(mode="after")
    def _within_the_bounds(self) -> PropertyOptions:
        for pid, field in properties_of(self, transient=False).items():
            if self.K is None:
                raise ValueError(f"{pid} is written without K, write K")
            if pid.startswith("angle") and field.profile is not None:
                raise ValueError(f"{pid} is an angle, a profile of the depth would scale it")
            if field.value is not None:
                si_value(pid, field.value)
            elif field.values is not None:
                zone_values(pid, field)
            else:
                to_si(1.0, field.unit, KINDS[pid])
        return self


def maps_exist(model, data) -> str | None:
    """Every map a property or the column reads is declared in [data.maps]."""
    read = {name: "the column" for name in model.map_names}
    for pid, field in properties_of(model, transient=False).items():
        if field.map is not None:
            read[field.map] = pid
    missing = sorted(set(read) - set(data.maps))
    if not missing:
        return None
    readers = ", ".join(f"{read[name]} reads {name!r}" for name in missing)
    return f"{readers}, which [data.maps] does not hold (it holds {sorted(data.maps) or 'nothing'})"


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
    zc, floor = float(profile.depth), float(profile.min_factor or 0.0)
    floor_depth = depth if floor == 0.0 else min(depth, -zc * math.log(floor))
    exact = -zc * math.expm1(-floor_depth / zc) + floor * (depth - floor_depth)
    return 100.0 * (float(np.sum(factors * thickness)) - exact) / exact


def warn_a_k_profile_on_few_layers(model) -> None:
    """Warn (never refuse) when a vertical K profile is resolved by fewer than 5 layers.

    A layer reads K at one depth of its own, so on few layers the layered transmissivity
    sum K(z_k) b_k departs from the integral of K over the column. The warning gives the
    error in per cent over the full column only when the configuration fixes it, that is
    an ungraded exponential profile, a constant aquifer thickness and layers that are
    shares of it. Otherwise the column of each cell or the law is not known here, and the
    warning carries no number. A one-layer solver gets the same warning, since it reads one
    K per column.
    """
    layers = model.layers
    profile = None if model.K is None else model.K.profile
    if profile is None or layers.count >= MIN_PROFILE_LAYERS:
        return
    uniform = model.bottom is None and (model.thickness is None or model.thickness.map is None)
    if profile.depth is not None and profile.depth_high is None and uniform and not layers.surfaces:
        depth = DEFAULT_THICKNESS_M if model.thickness is None else model.thickness.value
        error = _profile_transmissivity_error_pct(profile, layers, depth)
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
        f"[model.K] has a profile and [model] layers gives {layers.count}, "
        f"fewer than {MIN_PROFILE_LAYERS}: {detail}. Use at least {MIN_PROFILE_LAYERS} layers.",
        UserWarning,
        stacklevel=2,
    )


TRAITS = {
    "k_tensor": ("model", lambda model: any(getattr(model, pid) for pid in K_TENSOR_IDS)),
    "properties": (
        "model",
        lambda model: (
            bool(properties_of(model, transient=False))
            or model.thickness is not None
            or model.bottom is not None
        ),
    ),
}

RULES = {
    "refuse_a_map_the_data_do_not_hold": (("model", "data"), maps_exist),
    "warn_a_k_profile_on_few_layers": (("model",), warn_a_k_profile_on_few_layers),
}
