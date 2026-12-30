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
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import model_validator

from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.events import warn
from hydromodpy.grid import Grid
from hydromodpy.model.column import Column
from hydromodpy.model.layers import Layers, layer_proportions
from hydromodpy.model.profile import VerticalProfile, layer_depths, vertical_factor
from hydromodpy.model.raster import raster_cells
from hydromodpy.model.supports import CellSampling, Support, ZoneFractions, zone_fractions
from hydromodpy.options import Options, dev, expert, needs_one, user
from hydromodpy.terrain.dem import Raster
from hydromodpy.units import parse, to_si

PROPERTY_IDS = ("K", "Kv", "Sy", "Ss", "K22", "angle1", "angle2", "angle3")
K_TENSOR_IDS = ("K22", "angle1", "angle2", "angle3")
CATCHMENT = "catchment"
"""Zone name of a value that holds on the whole catchment."""

CONDUCTIVITY_IDS = ("K", "Kv", "K22")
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


# -- SI conversion and mapping -----------------------------------------------------------


def _bounded(pid: str, value: float, where: str | None = None) -> float:
    """Return a property value, refused outside its physical range.

    Parameters
    ----------
    pid : str
        Property name, a key of `BOUNDS` to be checked.
    value : float
        Value in SI, angles in degrees. From `units.to_si`.
    where : str | None, optional
        Place of the value named in the refusal, None for none. Set in
        `model.properties.zone_values`.

    Returns
    -------
    float
        `value` unchanged.

    Raises
    ------
    ValueError
        When the value is outside the bounds of the property.
    """
    if pid in BOUNDS:
        label, low, high, unit = BOUNDS[pid]
        if not low <= value <= high:
            place = "" if where is None else f" in {where}"
            raise ValueError(f"{label} ({pid}){place} = {value} outside [{low}, {high}] {unit}.")
    return value


def _bounded_cells(pid: str, values: np.ndarray, covered: np.ndarray | None, layer: int) -> None:
    """Refuse cells whose property is outside its physical range.

    Parameters
    ----------
    pid : str
        Property name, a property without bounds is not checked. Set in
        `model.properties.map_properties`.
    values : np.ndarray
        Value of each cell, in SI. Set in `model.properties._map_one`.
    covered : np.ndarray | None
        Cells that hold a value and are checked, None to check all cells. Set in
        `model.properties._map_one`.
    layer : int
        Index of the layer, 0 at the top, named in the refusal. Set in `model.properties._map_one`.

    Raises
    ------
    ConfigError
        When a checked cell is outside the bounds or not finite (E101).
    """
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
    """A value of a property in SI, a number or a text such as `'1e-5 m/s'`, within its bounds.

    Parameters
    ----------
    pid : str
        Property name, a key of `KINDS`.
    raw : float | str
        Value as written, a number or a text with its unit.
    unit : str | None, optional
        Unit of a value written as a number or a text without unit, None for SI. From
        `PropertyValue.unit`.
    where : str | None, optional
        Place of the value named in the refusal, None for none. Set in
        `model.properties.zone_values`.

    Returns
    -------
    float
        Value in SI, angles in degrees.

    Raises
    ------
    ValueError
        When the unit is given twice or the value is outside the bounds.
    """
    kind = KINDS[pid]
    number, inline = parse(raw) if isinstance(raw, str) else (float(raw), "")
    if inline and unit:
        raise ValueError(f"{pid} gives the unit of {raw!r} twice, keep it in the text")
    return _bounded(pid, float(to_si(number, inline or unit, kind)), where)


def zone_values(pid: str, field: PropertyValue, folder: Path = Path(".")) -> dict[str, float]:
    """The SI value of each zone, from `values` or from the table `path` of the project `folder`.

    Parameters
    ----------
    pid : str
        Property name.
    field : PropertyValue
        Table of the property in `[model]`, with `values` or `path`.
    folder : Path, optional
        Project folder where a relative `path` starts. From `Given.folder`.

    Returns
    -------
    dict[str, float]
        Value in SI of each zone, by zone name.

    Raises
    ------
    ConfigError
        When the table file is missing or has no `key_column` or `value_column` (E101).
    """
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

    Parameters
    ----------
    properties : Mapping[str, PropertyValue]
        Declared properties by name, from `model.properties.properties_of`.
    folder : Path, optional
        Project folder where the relative path of a zone table starts. From `Given.folder`.

    Returns
    -------
    dict[str, dict[str, float]]
        Value of each zone of each property in SI, multiplied by `factor`, NaN for a property read
        from a map.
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
    """Vertical conductivity (m/s): the declared field, else `K / K_over_Kv`.

    Parameters
    ----------
    K : np.ndarray
        Horizontal hydraulic conductivity, in m/s. From `Model.K` or `Sim.model`.
    K33 : np.ndarray | None
        Declared vertical hydraulic conductivity, in m/s, None when not declared. From `Model.K33`
        or `Sim.model`.
    K_over_Kv : float
        Ratio of horizontal to vertical conductivity, used when `K33` is None. From
        `Model.K_over_Kv` or `Sim.model`.

    Returns
    -------
    np.ndarray
        Vertical hydraulic conductivity in m/s.
    """
    return K / K_over_Kv if K33 is None else K33


def _coverage_hint(label: str, field: PropertyValue | None) -> str:
    """One sentence on where to find the value a cell is missing: its map, zones or key.

    Parameters
    ----------
    label : str
        Property name shown in the sentence.
    field : PropertyValue | None
        Table of the property in `[model]`, None when it is not declared. From
        `model.properties.properties_of` or set in `model.properties.require_positive_storage`.

    Returns
    -------
    str
        Sentence with a leading space, on the map, the zones or the key to fix.
    """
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
    """Refuse zero, negative, or non-finite values on any active cell.

    Parameters
    ----------
    values : np.ndarray
        Property on the cells, (nlay, n). Set in `model.properties.map_properties`.
    active : np.ndarray
        Cells that are active, (nlay, n). Set in `model.properties.map_properties`.
    label : str
        Property name shown in the refusal.
    field : PropertyValue | None
        Table of the property in `[model]`, None when it is not declared. From
        `model.properties.properties_of`.

    Raises
    ------
    SolverError
        When an active cell is zero, negative or not finite (E405).
    """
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

    Parameters
    ----------
    sy : np.ndarray | None
        Specific yield, (nlay, n), None when the model has none. From `Model.Sy` or set in
        `model.model.hydraulic_properties`.
    ss : np.ndarray | None
        Specific storage in 1/m, (nlay, n), None when the model has none. From `Model.Ss` or set in
        `model.model.hydraulic_properties`.
    active : np.ndarray
        Active cells, broadcast against (nlay, n). Set in `model.model.hydraulic_properties` or
        `solvers.check_storage`.
    convertible : np.ndarray
        True on the cells whose storage is the specific yield, broadcast against (nlay, n). Set in
        `model.model.hydraulic_properties` or `solvers.check_storage`.
    steady : np.ndarray
        One flag per period, True for a steady period. From `TimeAxis.steady`.
    properties : Mapping[str, PropertyValue] | None, optional
        Declared properties by name, used to word the hint, None for none. From
        `model.properties.properties_of`.

    Raises
    ------
    SolverError
        When a transient model reads a storage that is zero, negative or not finite (E405).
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
    fractions: dict[tuple[str, CellSampling], ZoneFractions],
    folder: Path,
) -> tuple[np.ndarray, np.ndarray]:
    """Map a property given per zone onto the cells.

    Parameters
    ----------
    pid : str
        Property name. Set in `model.properties.map_properties`.
    field : PropertyValue
        Table of the property in `[model]`, with `zones`. Set in `model.properties.map_properties`.
    grid : Grid
        Mesh that receives the values, from `pipeline.mesh.mesh_of`.
    supports : Mapping[str, Support]
        Zone supports by name, from `[model.zones]` and the geology.
    fractions : dict[tuple[str, CellSampling], ZoneFractions]
        Cache of zone shares by support name and sampling, filled here. Set in
        `model.properties.map_properties`.
    folder : Path
        Project folder where a relative `path` starts. From `Given.folder`.

    Returns
    -------
    values : np.ndarray
        Area-weighted sum of the zone values on each cell, in SI.
    covered : np.ndarray
        True on the cells that a zone reaches.

    Raises
    ------
    ConfigError
        When the zones are not declared or a zone has no value (E101).
    """
    sid = field.zones
    if sid not in supports:
        raise ConfigError(
            f"[model.{pid}] reads the zones {sid!r}, write [model.zones.{sid}] or load [data.{sid}]",
            code="E101",
        )
    key = (sid, field.sampling)
    if key not in fractions:
        fractions[key] = zone_fractions(grid, supports[sid], field.sampling)
    shares, values = fractions[key], zone_values(pid, field, folder)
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
    fractions: dict[tuple[str, CellSampling], ZoneFractions],
    read: dict[tuple[str, str, CellSampling], np.ndarray],
    folder: Path,
) -> np.ndarray:
    """Map one property onto the layers and cells.

    The value is uniform, read from a map or given per zone, then scaled by `factor` and the depth
    profile.

    Parameters
    ----------
    pid : str
        Property name. Set in `model.properties.map_properties`.
    field : PropertyValue
        Table of the property in `[model]`. Set in `model.properties.map_properties`.
    grid : Grid
        Mesh that receives the values, from `pipeline.mesh.mesh_of`.
    interfaces : np.ndarray
        Elevations in m of the ground, then of the base of each layer, (nlay + 1, n). Set in
        `model.properties.map_properties`.
    supports : Mapping[str, Support]
        Zone supports by name, from `[model.zones]` and the geology.
    maps : Mapping[str, Raster]
        Rasters by map name, from `[data.maps]`.
    fractions : dict[tuple[str, CellSampling], ZoneFractions]
        Cache of zone shares by support name and sampling, filled here. Set in
        `model.properties.map_properties`.
    read : dict[tuple[str, str, CellSampling], np.ndarray]
        Cache of cell averages by map name, mean and sampling, filled here. Set in
        `model.properties.map_properties`.
    folder : Path
        Project folder where a relative `path` starts. From `Given.folder`.

    Returns
    -------
    np.ndarray
        Property in SI, (nlay, n).

    Raises
    ------
    ConfigError
        When a map is not declared or a cell is outside the bounds (E101).
    """
    n, nlay = len(grid.cells), interfaces.shape[0] - 1
    covered, scale = None, 1.0
    if field.map is not None:
        mean = field.mean or ("geometric" if pid in CONDUCTIVITY_IDS else "arithmetic")
        if field.map not in maps:
            raise ConfigError(
                f"[model.{pid}] reads the map {field.map!r}, declare it under [data.maps]",
                code="E101",
            )
        key = (field.map, mean, field.sampling)
        if key not in read:
            read[key] = raster_cells(
                grid, maps[field.map], mean=mean, name=field.map, sampling=field.sampling
            )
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
    """Map the declared properties to `(nlay, n)` float64 SI arrays on `column` interfaces.

    Parameters
    ----------
    properties : Mapping[str, PropertyValue]
        Declared properties by name, from `model.properties.properties_of`.
    grid : Grid
        Mesh that receives the values, from `pipeline.mesh.mesh_of`.
    column : Column
        Layers of the mesh, with ground elevation, layer bottoms and active cells. Set in
        `model.model.build`.
    supports : Mapping[str, Support] | None, optional
        Zone supports by name, from `[model.zones]` and the geology, None for none.
    maps : Mapping[str, Raster] | None, optional
        Rasters by map name, from `[data.maps]`, None for none.
    folder : Path, optional
        Project folder where the relative path of a zone table starts. From `Given.folder`.

    Returns
    -------
    dict[str, np.ndarray]
        Arrays `K`, `K33` (None without Kv), `Sy`, `Ss` (zeros when absent) and the declared tensor
        properties, each (nlay, n) in SI.
    """
    interfaces = np.vstack([np.asarray(column.ground)[None, :], np.asarray(column.botm)])
    fractions: dict[tuple[str, CellSampling], ZoneFractions] = {}
    read: dict[tuple[str, str, CellSampling], np.ndarray] = {}
    mapped = {
        pid: _map_one(
            pid, field, grid, interfaces, supports or {}, maps or {}, fractions, read, folder
        )
        for pid, field in properties.items()
    }
    active = np.asarray(column.idomain) > 0
    require_positive(mapped["K"], active, "K", properties["K"])
    if "Kv" in mapped:
        over = (
            active & (mapped["Kv"] > mapped["K"]) & ~np.isclose(mapped["Kv"], mapped["K"], atol=0)
        )
        if over.any():
            warn(
                f"[model] Kv is above K in {'every cell' if over[active].all() else 'some cells'}. "
                "Layered ground lets less water through vertically: check the unit of Kv, or that "
                "the two are not swapped"
            )
    for pid in ("Kv", "K22"):
        if pid in mapped:
            require_positive(mapped[pid], active, pid, properties[pid])
    out = {"K": mapped["K"], "K33": mapped.get("Kv")}
    zero = np.zeros_like(mapped["K"])
    out["Sy"], out["Ss"] = mapped.get("Sy", zero), mapped.get("Ss", zero.copy())
    out.update({pid: mapped[pid] for pid in K_TENSOR_IDS if pid in mapped})
    return out


def properties_of(options: PropertyOptions, *, transient: bool) -> dict[str, PropertyValue]:
    """The properties the user declared, with the assumed storage of a transient model.

    Parameters
    ----------
    options : PropertyOptions
        Keys of the `[model]` table.
    transient : bool
        True for a transient model, which gets the assumed `Sy` and `Ss` when they are not declared.

    Returns
    -------
    dict[str, PropertyValue]
        Declared properties by name, empty when the model declares none.
    """
    found = {pid: getattr(options, pid) for pid in PROPERTY_IDS}
    found = {pid: field for pid, field in found.items() if field is not None}
    if found and transient:
        for pid, value in (("Sy", options.assumed_Sy), ("Ss", options.assumed_Ss)):
            found.setdefault(pid, PropertyValue(value=value))
    return found


# -- options, traits and rules -----------------------------------------------------------


class PropertyValue(Options):
    """One property of [model]: a uniform value, a map, or a value per zone, with an optional profile."""

    shorthand = "value"
    choices = (
        {
            "value": (),
            "map": ("unit", "mean", "sampling"),
            "zones": ("unit", "values", "path", "key_column", "value_column", "sampling"),
        },
        {"values": (), "path": ("key_column", "value_column")},
    )
    ties = (needs_one(None, "value", "map", "zones"), needs_one("zones", "values", "path"))

    value: float | str | None = user(
        None,
        unset="the property comes from map or zones",
        examples=["5e-5 m/s"],
        description="One value for the whole aquifer: a number in SI, or a text with its unit.",
    )
    map: str | None = user(
        None,
        unset="the property is value, or comes from zones",
        examples=["k_map"],
        description="Name of a map of [data.maps] that gives the property on each pixel.",
    )
    mean: Literal["arithmetic", "geometric", "harmonic"] | None = expert(
        None,
        unset="geometric for a conductivity, arithmetic for the others",
        examples=["harmonic"],
        description="Mean of the pixels of a cell. For a conductivity the geometric mean is the "
        "one of a flow in two directions (Matheron, 1967).",
    )
    zones: str | None = user(
        None,
        unset="the property is value, or comes from map",
        examples=["geology"],
        description='Zones the property has one value on: an entry of [model.zones], or "geology" '
        "for the map of [data.geology].",
    )
    values: dict[str, float | str] | None = user(
        None,
        min_length=1,
        unset="the values of the zones come from path",
        examples=[{"granite": "1e-6 m/s", "schist": "5e-6 m/s"}],
        description="Value of each zone, by its name.",
        fit="log",
    )
    path: Path | None = user(
        None,
        unset="the values of the zones are written in values",
        examples=["k_by_zone.csv"],
        description="CSV table with one row per zone, its name and its value.",
    )
    key_column: str = user("zone", description="Column of the table that holds the zone names.")
    value_column: str = user("value", description="Column of the table that holds the values.")
    unit: str | None = user(
        None,
        unset="SI",
        examples=["m/day"],
        description="Unit of the map, of the values of the zones or of the table. A map whose "
        "entry in [data.maps] has a unit takes none here.",
    )
    factor: float = user(
        1.0,
        gt=0,
        unit="-",
        description="Number the value, the map or the values of the zones are multiplied by. It "
        "calibrates a whole map with one number.",
        fit="log",
    )
    profile: VerticalProfile | None = user(
        None,
        unset="the same value at every depth",
        examples=["20 m"],
        description="Factor that changes the property with the depth under the ground.",
    )
    sampling: CellSampling = dev(
        CellSampling(), description="How a cell reads the pixels of a map, or the zones it holds."
    )

    @model_validator(mode="after")
    def _complete(self) -> PropertyValue:
        """No zone is called "catchment", which names a uniform value."""
        if CATCHMENT in (self.values or {}):
            raise ValueError(f"{CATCHMENT!r} names a uniform value, give the zone another name")
        return self


class PropertyOptions(Options):
    """The keys of [model] that give the hydraulic properties of the aquifer."""

    choices = ({"Kv": (), "K_over_Kv": ()},)

    K: PropertyValue | None = user(
        None,
        unit="m/s",
        unset="the model has no aquifer property, for a solver that reads none",
        examples=["5e-5 m/s", {"map": "k_map", "unit": "m/s"}],
        description="Hydraulic conductivity along the layers, the horizontal one.",
        words="HK KX permeability",
        fit="log",
    )
    Kv: PropertyValue | None = user(
        None,
        unit="m/s",
        unset="K divided by K_over_Kv",
        examples=["5e-6 m/s"],
        description="Hydraulic conductivity across the layers, the vertical one.",
        words="VKA K33 permeability",
        fit="log",
    )
    K_over_Kv: float | None = user(
        None,
        gt=0,
        unit="-",
        unset="1, unless Kv is written",
        examples=[10.0],
        description="Ratio of the horizontal to the vertical conductivity. A larger one holds the "
        "vertical flow back.",
        words="anisotropy VKA",
        fit="log",
    )
    Sy: PropertyValue | None = user(
        None,
        unit="-",
        unset="assumed_Sy in a transient run",
        examples=["2 %"],
        description="Specific yield, the water a rock gives when its water table falls.",
        words="drainable porosity storage",
        fit="log",
    )
    Ss: PropertyValue | None = user(
        None,
        unit="1/m",
        unset="assumed_Ss in a transient run",
        examples=["1e-5 1/m"],
        description="Specific storage, the water a full rock gives when its head falls.",
        words="storage STO",
        fit="log",
    )
    largest_anisotropy: float = dev(
        1.0e4,
        gt=1.0,
        unit="-",
        description="A warning says when K_over_Kv is above this. Kv written by mistake as a "
        "ratio gives such a value.",
    )
    assumed_Sy: float = expert(
        0.05,
        gt=0,
        le=1,
        unit="-",
        description="Specific yield of a transient run that writes no Sy. 0.05 is a weathered "
        "bedrock.",
    )
    assumed_Ss: float = expert(
        1e-5,
        gt=0,
        le=1e-3,
        unit="1/m",
        description="Specific storage of a transient run that writes no Ss. 1e-5 is a weathered "
        "bedrock.",
    )
    K22: PropertyValue | None = expert(
        None,
        unit="m/s",
        unset="K, the same in every horizontal direction",
        examples=["1e-5 m/s"],
        description="Hydraulic conductivity on the second horizontal axis, at a right angle to K.",
        words="anisotropy KY HANI",
        fit="log",
    )
    angle1: PropertyValue | None = expert(
        None,
        unit="degrees",
        unset="the first axis is the x axis",
        examples=[30.0],
        description="Angle of the axis of K in the horizontal plane, from the x axis, "
        "counterclockwise.",
    )
    angle2: PropertyValue | None = expert(
        None,
        unit="degrees",
        unset="the axis of K is horizontal",
        examples=[15.0],
        description="Angle between the axis of K and the horizontal plane.",
    )
    angle3: PropertyValue | None = expert(
        None,
        unit="degrees",
        unset="no rotation around the axis of K",
        examples=[10.0],
        description="Rotation of the two other axes around the axis of K.",
    )

    @model_validator(mode="after")
    def _within_the_bounds(self) -> PropertyOptions:
        """A property is written with K, inside its physical range, and an angle has no profile."""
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
    """Every map a property or the column reads is declared in [data.maps].

    Parameters
    ----------
    model : ModelOptions
        The `[model]` table.
    data : DataOptions
        The `[data]` table.

    Returns
    -------
    str | None
        Refusal sentence, None when all maps are declared.
    """
    read = {name: "the column" for name in model.map_names}
    for pid, field in properties_of(model, transient=False).items():
        if field.map is not None:
            read[field.map] = pid
    missing = sorted(set(read) - set(data.maps))
    if not missing:
        return None
    readers = ", ".join(f"{read[name]} reads {name!r}" for name in missing)
    return f"{readers}, which [data.maps] does not hold (it holds {sorted(data.maps) or 'nothing'})"


def refuse_a_map_unit_written_twice(model, data) -> str | None:
    """Refuse a property whose unit is on the map and on the property, which converts it twice.

    Parameters
    ----------
    model : ModelOptions
        The `[model]` table.
    data : DataOptions
        The `[data]` table.

    Returns
    -------
    str | None
        Refusal sentence, None when each unit is given once.
    """
    for pid, field in properties_of(model, transient=False).items():
        entry = None if field.map is None else data.maps.get(field.map)
        if entry is not None and entry.unit is not None and field.unit is not None:
            return (
                f"[data.maps.{field.map}] and [model.{pid}] both give the unit of the map, "
                f"which would convert it twice: remove unit from [model.{pid}]"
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

    Parameters
    ----------
    profile : VerticalProfile
        Depth profile of K, exponential and not graded. Set in
        `model.properties.warn_a_k_profile_on_few_layers`.
    layers : Layers
        Layering of the column, from `[model.layers]`.
    depth_m : float
        Thickness of the column in m. Set in `model.properties.warn_a_k_profile_on_few_layers`.

    Returns
    -------
    float
        Relative error in per cent of the layered transmissivity against the exact integral.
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
    """Warn (never refuse) when a vertical K profile is resolved by too few layers.

    A layer reads K at one depth of its own, so on few layers the layered transmissivity
    sum K(z_k) b_k departs from the integral of K over the column. The warning gives the
    error in per cent over the full column only when the configuration fixes it, that is
    an ungraded exponential profile, a constant aquifer thickness and layers that are
    shares of it. Otherwise the column of each cell or the law is not known here, and the
    warning carries no number. A one-layer solver gets the same warning, since it reads one
    K per column.

    Parameters
    ----------
    model : ModelOptions
        The `[model]` table.
    """
    layers = model.layers
    profile = None if model.K is None else model.K.profile
    if profile is None or layers.count >= profile.fewest_layers:
        return
    uniform = model.bottom is None and (model.thickness is None or model.thickness.map is None)
    if profile.depth is not None and profile.depth_high is None and uniform and not layers.surfaces:
        depth = model.assumed_thickness if model.thickness is None else model.thickness.value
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
    warn(
        f"[model.K] has a profile and [model] layers gives {layers.count}, "
        f"fewer than {profile.fewest_layers}: {detail}. Use at least {profile.fewest_layers} layers.",
    )


def warn_an_unusual_anisotropy(model) -> None:
    """Warn (never refuse) when K_over_Kv is under 1 or very large.

    Parameters
    ----------
    model : ModelOptions
        The `[model]` table.
    """
    ratio = model.K_over_Kv
    if ratio is None or 1.0 <= ratio <= model.largest_anisotropy:
        return
    if ratio < 1.0:
        said = "makes the vertical conductivity larger than the horizontal one. It is K / Kv"
    else:
        said = f"is above {model.largest_anisotropy:g}, so the layers hardly exchange water"
    warn(f"[model] K_over_Kv = {ratio:g} {said}: check that it is not a conductivity")


def warn_a_storage_nobody_wrote(model, run, calibration) -> None:
    """Warn (never refuse) when a transient run takes the assumed Sy or Ss.

    Writing `assumed_Sy` or `assumed_Ss` accepts the value. A calibrated storage is written by its
    trials. On one layer the water table is in every cell, where Sy stores nearly all the water, so
    Ss is named on several layers only.

    Parameters
    ----------
    model : ModelOptions
        The `[model]` table.
    run : RunOptions
        The `[run]` table.
    calibration : CalibrationOptions | None
        The `[calibration]` table, None without one.
    """
    if run.regime == "steady" or not properties_of(model, transient=False):
        return
    fitted = set()
    if calibration is not None:
        fitted = {one.key or f"model.{name}" for name, one in calibration.parameters.items()}
    assumed = [
        (pid, getattr(model, f"assumed_{pid}"), unit)
        for pid, unit in (("Sy", ""), ("Ss", " 1/m"))
        if getattr(model, pid) is None
        and (pid == "Sy" or model.layers.count > 1)
        and f"assumed_{pid}" not in model.model_fields_set
        and not any(key.startswith(f"model.{pid}") for key in fitted)
    ]
    if assumed:
        values = " and ".join(f"{pid} = {value:g}{unit}" for pid, value, unit in assumed)
        names = " and ".join(pid for pid, _, _ in assumed)
        warn(
            f"the run is transient and [model] writes no {names.replace('and', 'nor')}: it takes "
            f"{values}, the order of a weathered bedrock. Write {names} in [model]"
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
    "refuse_a_map_unit_written_twice": (("model", "data"), refuse_a_map_unit_written_twice),
    "warn_a_k_profile_on_few_layers": (("model",), warn_a_k_profile_on_few_layers),
    "warn_an_unusual_anisotropy": (("model",), warn_an_unusual_anisotropy),
    "warn_a_storage_nobody_wrote": (("model", "run", "calibration"), warn_a_storage_nobody_wrote),
}
