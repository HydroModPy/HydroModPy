"""The one description of every field a run stores, and of the station series it writes.

A solver writes a field by its name in `FIELDS`, so a reader finds its units (UDUNITS),
axes, CF attributes, and spatial reduction in this one place. Every field sits at its own
name in the flat root of `fields.zarr`. Aquifer budget terms start with `budget_` and
follow the solver sign rule: positive enters the aquifer, negative leaves it. Terms that
must not be summed into the aquifer budget (a subset of another term, or a boundary-to-
boundary transfer) do not start with `budget_`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

# %% constants
BUDGET_SIGN_RULE = "positive enters the aquifer, negative leaves it"
"""Sign of every aquifer budget field, written as the `sign_convention` attribute."""

AQUIFER_SUBSET_TERMS = frozenset({"constant_head_stream"})
"""Flux fields that carry the aquifer sign rule but are already inside a `budget_*` term."""

Reduction = Literal["sum", "mean", "none"]
"""How a field reduces over space: sum for extensive m3/s per cell, mean for intensive, none."""

DIMENSIONS = {
    "time_layer_face": ("time", "layer", "face"),
    "time_face": ("time", "face"),
    "layer_face": ("layer", "face"),
    "face": ("face",),
    "time_connection": ("time", "connection"),
    "connection_pair": ("connection", "two"),
}
"""Axis names of each field shape in `fields.zarr`."""


# %% what a field and a series are
@dataclass(frozen=True)
class Field:
    """One stored or derived field: units, axes, CF attributes, and spatial reduction.

    Parameters
    ----------
    units : str
        Unit of the values (UDUNITS).
    shape : str
        Name of the axes of the array, a key of `fields.DIMENSIONS`.
    long_name : str
        Descriptive name, written as the CF `long_name` attribute.
    quantity : str
        Kind of physical quantity, such as "head" or "cell_flow".
    label : str
        Short name shown on figures.
    reduction : Reduction, optional
        How the field reduces over space: "sum" for an extensive m3/s per cell, "mean" for an
        intensive value, or "none".
    standard_name : str, optional
        CF standard name, empty when the field has none.
    cell_methods : str, optional
        CF `cell_methods` attribute, empty to write none.
    derived_by : str, optional
        Origin of the values: "solver", "read" or "core".
    csdms : str, optional
        CSDMS standard name, empty when the field has none.
    sign : str | None, optional
        Sign the values can take: "positive", "negative" or "both". None when not stated.
    log : bool | None, optional
        True when the field is drawn on a logarithmic scale, None to keep the default of its
        quantity.
    observed : str | None, optional
        Variable of the observed data comparable with the field, None when there is none.
    classes : tuple[tuple[int, str], ...], optional
        Pairs (value, name) of the classes of a categorical field, empty otherwise.
    stored_at : str, optional
        Step of the run that stores the field, such as "extract" or "prepare_solver".
    grid_mapping : str, optional
        Name of the CF grid mapping variable, empty to write none.
    """

    units: str
    shape: str
    long_name: str
    quantity: str
    label: str
    reduction: Reduction = "mean"
    standard_name: str = ""
    cell_methods: str = "time: point area: mean"
    derived_by: str = "solver"
    csdms: str = ""
    sign: str | None = None
    log: bool | None = None
    observed: str | None = None
    classes: tuple[tuple[int, str], ...] = ()
    stored_at: str = "extract"
    grid_mapping: str = "crs"


@dataclass(frozen=True)
class Series:
    """One station series of `tables/timeseries.parquet` (no Zarr array).

    Parameters
    ----------
    long_name : str
        Descriptive name of the series.
    units : str
        Unit of the values (UDUNITS).
    quantity : str
        Kind of physical quantity, such as "flow" or "head".
    label : str
        Short name shown on figures.
    shape : str, optional
        Axes of the series, "time" by default.
    standard_name : str, optional
        CF standard name, empty when the series has none.
    sign : str | None, optional
        Sign the values can take: "positive", "negative" or "both". None when not stated.
    log : bool | None, optional
        True when the series is drawn on a logarithmic scale, None to keep the default of its
        quantity.
    observed : str | None, optional
        Variable of the observed data comparable with the series, None when there is none.
    classes : tuple[tuple[int, str], ...], optional
        Pairs (value, name) of the classes of a categorical series, empty otherwise.
    """

    long_name: str
    units: str
    quantity: str
    label: str
    shape: str = "time"
    standard_name: str = ""
    sign: str | None = None
    log: bool | None = None
    observed: str | None = None
    classes: tuple[tuple[int, str], ...] = ()


# %% names and attributes
def solute_slug(name: str) -> str:
    """Lowercase alphanumeric identifier of a solute name, for `concentration_<slug>`.

    Parameters
    ----------
    name : str
        Name of the solute, converted to a string.

    Returns
    -------
    str
        Name in lowercase, each run of other characters replaced by `_`.

    Raises
    ------
    ValueError
        When the name has no letter or digit.
    """
    slug = re.sub(r"[^A-Za-z0-9]+", "_", str(name).strip()).strip("_").lower()
    if not slug:
        raise ValueError(f"solute name {name!r} has no alphanumeric character")
    return slug


def cf_attributes(name: str) -> dict[str, object]:
    """The CF-1.11 / UGRID-1.0 attributes of a field written on its Zarr array.

    Parameters
    ----------
    name : str
        Name of the field, a key of `fields.FIELDS`.

    Returns
    -------
    dict[str, object]
        Attributes of the Zarr array, by attribute name.
    """
    f = FIELDS[name]
    attrs: dict[str, object] = {"long_name": f.long_name, "units": f.units}
    if f.standard_name:
        attrs["standard_name"] = f.standard_name
    if f.cell_methods:
        attrs["cell_methods"] = f.cell_methods
    if f.grid_mapping:
        attrs["grid_mapping"] = f.grid_mapping
    if f.csdms:
        attrs["csdms_standard_name"] = f.csdms
    if name.startswith("budget_") or name in AQUIFER_SUBSET_TERMS:
        attrs["sign_convention"] = BUDGET_SIGN_RULE
    if "face" in DIMENSIONS[f.shape]:
        attrs["mesh"] = "mesh"
        attrs["location"] = "face"
        if name != "cell_area":
            attrs["cell_measures"] = "area: cell_area"
    return attrs


# %% the registry of the fields
FIELDS = {
    "head": Field(
        units="m",
        shape="time_layer_face",
        long_name="Groundwater hydraulic head per layer and mesh face",
        quantity="head",
        label="Hydraulic head",
        reduction="mean",
        csdms="subsurface_water__hydraulic_head",
    ),
    "concentration": Field(
        units="kg m-3",
        shape="time_layer_face",
        long_name="Dissolved solute mass concentration in groundwater",
        quantity="concentration",
        label="Concentration",
        reduction="mean",
        csdms="subsurface_water__mass_concentration",
    ),
    "connection_flow": Field(
        units="m3 s-1",
        shape="time_connection",
        long_name="Groundwater volume flow from the first to the second cell of each connection",
        quantity="flow",
        label="Connection flow",
        reduction="none",
        cell_methods="time: mean",
        csdms="subsurface_water__volume_flux",
        sign="both",
        grid_mapping="",
    ),
    "connection_cells": Field(
        units="1",
        shape="connection_pair",
        long_name="Flat cell indices (layer times face count plus face) of each connection, smaller first",
        quantity="index",
        label="Connection cells",
        reduction="none",
        cell_methods="",
        csdms="model_grid_cell__index",
        grid_mapping="",
    ),
    "saturated_fraction": Field(
        units="1",
        shape="time_layer_face",
        long_name="Saturated fraction of the cell thickness",
        quantity="fraction",
        label="Saturated fraction",
        reduction="mean",
        cell_methods="time: mean area: mean",
    ),
    "specific_discharge_x": Field(
        units="m s-1",
        shape="time_layer_face",
        long_name="Darcy specific discharge at the cell centre, easting component",
        quantity="velocity",
        label="Specific discharge x",
        reduction="mean",
        cell_methods="time: mean area: mean",
        sign="both",
    ),
    "specific_discharge_y": Field(
        units="m s-1",
        shape="time_layer_face",
        long_name="Darcy specific discharge at the cell centre, northing component",
        quantity="velocity",
        label="Specific discharge y",
        reduction="mean",
        cell_methods="time: mean area: mean",
        sign="both",
    ),
    "specific_discharge_z": Field(
        units="m s-1",
        shape="time_layer_face",
        long_name="Darcy specific discharge at the cell centre, upward component",
        quantity="velocity",
        label="Specific discharge z",
        reduction="mean",
        cell_methods="time: mean area: mean",
        sign="both",
    ),
    "water_table_altitude": Field(
        units="m",
        shape="time_face",
        long_name="Altitude of the water table at the topmost saturated layer",
        quantity="head",
        label="Water-table altitude",
        reduction="mean",
        csdms="subsurface_water_top_surface__elevation",
    ),
    "water_table_depth": Field(
        units="m",
        shape="time_face",
        long_name="Depth of the water table below land surface",
        quantity="depth",
        label="Water-table depth",
        reduction="mean",
        standard_name="water_table_depth",
        derived_by="read",
        csdms="subsurface_water_top_surface__depth",
    ),
    "seepage_mask": Field(
        units="1",
        shape="time_face",
        long_name="Binary indicator of seepage cells where the water table outcrops",
        quantity="category",
        label="Seepage mask",
        reduction="none",
        cell_methods="time: point area: maximum",
        derived_by="read",
        csdms="subsurface_water__seepage_binary_indicator",
        classes=((0, "no seepage"), (1, "seepage")),
    ),
    "budget_recharge": Field(
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Groundwater recharge volumetric flux (positive enters the aquifer)",
        quantity="cell_flow",
        label="Recharge",
        reduction="sum",
        cell_methods="time: mean area: sum",
        csdms="subsurface_water__recharge_volume_flux",
        sign="positive",
    ),
    "budget_drain": Field(
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Groundwater flux exchanged with drains (negative leaves the aquifer)",
        quantity="cell_flow",
        label="Drain flow",
        reduction="sum",
        cell_methods="time: mean area: sum",
        csdms="subsurface_water__drain_volume_flux",
        sign="negative",
    ),
    "budget_drain_to_mover": Field(
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Drain groundwater flux forwarded to the water mover (negative leaves the aquifer)",
        quantity="cell_flow",
        label="Drain to mover",
        reduction="sum",
        cell_methods="time: mean area: sum",
        csdms="subsurface_water__drain_volume_flux",
        sign="negative",
    ),
    "budget_storage": Field(
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Total storage term of the cell water balance (positive enters the aquifer from storage)",
        quantity="cell_flow",
        label="Storage flow",
        reduction="sum",
        cell_methods="time: mean area: sum",
        csdms="subsurface_water__storage_volume_flux",
    ),
    "budget_storage_elastic": Field(
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Elastic specific-storage term of the cell water balance (positive enters the aquifer from storage)",
        quantity="cell_flow",
        label="Elastic storage flow",
        reduction="sum",
        cell_methods="time: mean area: sum",
        csdms="subsurface_water__specific_storage_volume_flux",
    ),
    "budget_storage_yield": Field(
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Unconfined specific-yield term of the cell water balance (positive enters the aquifer from storage)",
        quantity="cell_flow",
        label="Yield storage flow",
        reduction="sum",
        cell_methods="time: mean area: sum",
        csdms="subsurface_water__specific_yield_volume_flux",
    ),
    "budget_evapotranspiration": Field(
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Evapotranspiration flux drawn from the aquifer (negative leaves the aquifer)",
        quantity="cell_flow",
        label="Evapotranspiration",
        reduction="sum",
        cell_methods="time: mean area: sum",
        csdms="subsurface_water__evapotranspiration_volume_flux",
        sign="negative",
    ),
    "budget_general_head": Field(
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Flux across general-head boundary cells (positive enters the aquifer)",
        quantity="cell_flow",
        label="General-head flow",
        reduction="sum",
        cell_methods="time: mean area: sum",
        csdms="subsurface_water__general_head_volume_flux",
    ),
    "budget_river": Field(
        units="m3 s-1",
        shape="time_layer_face",
        long_name="River leakage flux exchanged with the aquifer (positive enters the aquifer)",
        quantity="cell_flow",
        label="River leakage",
        reduction="sum",
        cell_methods="time: mean area: sum",
        csdms="subsurface_water__river_exchange_volume_flux",
    ),
    "budget_well": Field(
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Well injection or withdrawal flux (positive enters the aquifer)",
        quantity="cell_flow",
        label="Well flow",
        reduction="sum",
        cell_methods="time: mean area: sum",
        csdms="subsurface_water__well_volume_flux",
    ),
    "budget_dry_deficit": Field(
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Water a dry cell lacks for its sinks (positive, it cancels the part not taken)",
        quantity="cell_flow",
        label="Lack of dry cells",
        reduction="sum",
        cell_methods="time: mean area: sum",
        csdms="subsurface_water__dry_cell_deficit_volume_flux",
    ),
    "budget_stream": Field(
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Streambed leakage flux exchanged with the stream network (positive enters the aquifer)",
        quantity="cell_flow",
        label="Stream leakage",
        reduction="sum",
        cell_methods="time: mean area: sum",
        csdms="subsurface_water__stream_exchange_volume_flux",
    ),
    "budget_lake": Field(
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Lakebed leakage flux exchanged with lakes (positive enters the aquifer)",
        quantity="cell_flow",
        label="Lake leakage",
        reduction="sum",
        cell_methods="time: mean area: sum",
        csdms="subsurface_water__lake_exchange_volume_flux",
    ),
    "budget_constant_head": Field(
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Flux across constant-head boundary cells (positive enters the aquifer)",
        quantity="cell_flow",
        label="Constant-head flow",
        reduction="sum",
        cell_methods="time: mean area: sum",
        csdms="subsurface_water__constant_head_volume_flux",
    ),
    "budget_surface_excess": Field(
        units="m3 s-1",
        shape="time_face",
        long_name="Saturation-excess outflow at the land surface (negative leaves the aquifer)",
        quantity="cell_flow",
        label="Surface excess",
        reduction="sum",
        cell_methods="time: mean area: sum",
        csdms="land_surface__saturation_excess_volume_flux",
        sign="negative",
    ),
    "constant_head_stream": Field(
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Subset of constant-head flux on stream cells (positive enters the aquifer, already in budget_constant_head)",
        quantity="cell_flow",
        label="Stream constant-head flow",
        reduction="sum",
        cell_methods="time: mean area: sum",
        csdms="subsurface_water__stream_constant_head_volume_flux",
    ),
    "transfer_lake": Field(
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Lake outflow transferred to the water mover (not an aquifer budget term)",
        quantity="cell_flow",
        label="Lake transfer to mover",
        reduction="sum",
        cell_methods="time: mean area: sum",
        csdms="subsurface_water__lake_to_mover_volume_flux",
    ),
    "transfer_stream": Field(
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Stream outflow transferred to the water mover (not an aquifer budget term)",
        quantity="cell_flow",
        label="Stream transfer to mover",
        reduction="sum",
        cell_methods="time: mean area: sum",
        csdms="subsurface_water__stream_to_mover_volume_flux",
    ),
    "transfer_mover": Field(
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Water mover transfer flux between boundary packages (not an aquifer budget term)",
        quantity="cell_flow",
        label="Mover transfer flow",
        reduction="sum",
        cell_methods="time: mean area: sum",
        csdms="subsurface_water__mover_volume_flux",
    ),
    "drain_outflow": Field(
        units="m3 s-1",
        shape="time_face",
        long_name="Positive groundwater outflow to drains summed over layers",
        quantity="cell_flow",
        label="Drain outflow",
        reduction="sum",
        cell_methods="time: mean area: sum",
        derived_by="read",
        csdms="subsurface_water__outflow_volume_flux",
        sign="positive",
    ),
    "groundwater_release": Field(
        units="m3 s-1",
        shape="time_face",
        long_name="Positive groundwater release to drains, streams, lakes, or land surface",
        quantity="cell_flow",
        label="Groundwater release",
        reduction="sum",
        cell_methods="time: mean area: sum",
        derived_by="read",
        csdms="subsurface_water__release_volume_flux",
        sign="positive",
    ),
    "drain_outflow_accumulated": Field(
        units="m3 s-1",
        shape="time_face",
        long_name="Drain outflow accumulated downstream along surface drainage paths",
        quantity="flow",
        label="Accumulated drain outflow",
        reduction="none",
        cell_methods="time: mean area: sum",
        derived_by="read",
        csdms="subsurface_water__accumulation_volume_flux",
        sign="positive",
        log=True,
    ),
    "groundwater_release_accumulated": Field(
        units="m3 s-1",
        shape="time_face",
        long_name="Groundwater release accumulated downstream along surface drainage paths",
        quantity="flow",
        label="Accumulated groundwater release",
        reduction="none",
        cell_methods="time: mean area: sum",
        derived_by="read",
        csdms="subsurface_water__release_accumulation_volume_flux",
        sign="positive",
        log=True,
    ),
    "seepage_concentration": Field(
        units="kg m-3",
        shape="time_face",
        long_name="Flow-weighted solute concentration of groundwater released at seepage cells",
        quantity="concentration",
        label="Seepage concentration",
        reduction="mean",
        derived_by="read",
        csdms="subsurface_water__seepage_mass_concentration",
    ),
    "seepage_mass_flow": Field(
        units="kg s-1",
        shape="time_face",
        long_name="Solute mass flux carried out by groundwater release per cell",
        quantity="mass_flux",
        label="Seepage mass flow",
        reduction="sum",
        cell_methods="time: mean area: sum",
        derived_by="read",
        csdms="subsurface_water__seepage_mass_flux",
    ),
    "seepage_mass": Field(
        units="kg",
        shape="time_face",
        long_name="Cumulative solute mass carried out by groundwater release since run start",
        quantity="mass",
        label="Cumulative seepage mass",
        reduction="sum",
        cell_methods="time: sum area: sum",
        derived_by="read",
        csdms="subsurface_water__seepage_accumulated_mass",
    ),
    "ground_altitude": Field(
        units="m",
        shape="face",
        long_name="Land surface altitude at mesh faces",
        quantity="elevation",
        label="Ground altitude",
        reduction="mean",
        standard_name="surface_altitude",
        cell_methods="area: mean",
        derived_by="core",
        csdms="land_surface__elevation",
        stored_at="prepare_solver",
    ),
    "cell_area": Field(
        units="m2",
        shape="face",
        long_name="Horizontal planimetric area of each mesh cell",
        quantity="area",
        label="Cell area",
        reduction="sum",
        standard_name="cell_area",
        cell_methods="area: sum",
        derived_by="core",
        stored_at="prepare_solver",
    ),
    "catchment_fraction": Field(
        units="1",
        shape="face",
        long_name="Share of each cell area lying inside the catchment",
        quantity="fraction",
        label="Catchment fraction",
        reduction="mean",
        cell_methods="area: mean",
        derived_by="core",
        stored_at="prepare_solver",
    ),
    "drain_altitude": Field(
        units="m",
        shape="face",
        long_name="Drain elevation at each mesh face, NaN where no drain sits",
        quantity="elevation",
        label="Drain altitude",
        reduction="mean",
        cell_methods="area: point",
        derived_by="core",
        stored_at="prepare_solver",
    ),
    "descent_receiver": Field(
        units="1",
        shape="face",
        long_name="Downslope receiver face index of each cell, -1 at base level or outlet",
        quantity="index",
        label="Descent receiver",
        reduction="none",
        cell_methods="area: point",
        derived_by="core",
        stored_at="prepare_solver",
    ),
    "streambed_altitude": Field(
        units="m",
        shape="face",
        long_name="Streambed top altitude at mesh faces, NaN where no stream reach sits",
        quantity="elevation",
        label="Streambed altitude",
        reduction="mean",
        cell_methods="area: point",
        csdms="channel_bottom_water-sediment__elevation",
    ),
    "streambed_disconnection_head": Field(
        units="m",
        shape="face",
        long_name="Head below which a stream reach disconnects from the aquifer, NaN where no reach sits",
        quantity="elevation",
        label="Streambed disconnection head",
        reduction="mean",
        cell_methods="area: point",
        csdms="channel_bottom_water-sediment__elevation",
    ),
    "layer_top": Field(
        units="m",
        shape="layer_face",
        long_name="Top altitude of each model layer at mesh faces",
        quantity="elevation",
        label="Layer top",
        reduction="mean",
        cell_methods="area: mean",
        derived_by="core",
    ),
    "layer_bottom": Field(
        units="m",
        shape="layer_face",
        long_name="Bottom altitude of each model layer at mesh faces",
        quantity="elevation",
        label="Layer bottom",
        reduction="mean",
        cell_methods="area: mean",
        derived_by="core",
    ),
    "cell_activity": Field(
        units="1",
        shape="layer_face",
        long_name="Cell activity flag: 1 active, 0 inactive, -1 vertical pass-through",
        quantity="category",
        label="Cell activity",
        reduction="none",
        cell_methods="area: point",
        csdms="subsurface_layer__activity_indicator",
        classes=((-1, "pass-through"), (0, "inactive"), (1, "active")),
    ),
    "recharge_rate": Field(
        units="m s-1",
        shape="time_face",
        long_name="Prescribed groundwater recharge rate per unit area",
        quantity="rate",
        label="Recharge rate",
        reduction="mean",
        cell_methods="time: mean area: mean",
        derived_by="core",
    ),
    "potential_evapotranspiration_rate": Field(
        units="m s-1",
        shape="time_face",
        long_name="Prescribed potential evapotranspiration rate per unit area",
        quantity="rate",
        label="Potential evapotranspiration rate",
        reduction="mean",
        cell_methods="time: mean area: mean",
        derived_by="core",
    ),
    "hydraulic_conductivity": Field(
        units="m s-1",
        shape="layer_face",
        long_name="Saturated horizontal hydraulic conductivity along the first principal axis",
        quantity="conductivity",
        label="Hydraulic conductivity",
        reduction="mean",
        cell_methods="area: mean",
        derived_by="core",
        csdms="subsurface_water__hydraulic_conductivity",
    ),
    "hydraulic_conductivity_k22": Field(
        units="m s-1",
        shape="layer_face",
        long_name="Saturated hydraulic conductivity along the second axis of the K tensor",
        quantity="conductivity",
        label="Conductivity K22",
        reduction="mean",
        cell_methods="area: mean",
        derived_by="core",
        csdms="subsurface_water__hydraulic_conductivity_second_axis",
    ),
    "hydraulic_conductivity_k33": Field(
        units="m s-1",
        shape="layer_face",
        long_name="Saturated hydraulic conductivity along the third axis of the K tensor (vertical when untilted)",
        quantity="conductivity",
        label="Conductivity K33",
        reduction="mean",
        cell_methods="area: mean",
        derived_by="core",
        csdms="subsurface_water__hydraulic_conductivity_third_axis",
    ),
    "conductivity_tensor_angle1": Field(
        units="degree",
        shape="layer_face",
        long_name="Azimuth turn of the first hydraulic conductivity axis from east toward north",
        quantity="azimuth",
        label="K tensor angle 1",
        reduction="mean",
        cell_methods="area: mean",
        derived_by="core",
        csdms="subsurface_water__hydraulic_conductivity_tensor_angle1",
    ),
    "conductivity_tensor_angle2": Field(
        units="degree",
        shape="layer_face",
        long_name="Pitch rise of the first hydraulic conductivity axis above the horizontal",
        quantity="angle",
        label="K tensor angle 2",
        reduction="mean",
        cell_methods="area: mean",
        derived_by="core",
        csdms="subsurface_water__hydraulic_conductivity_tensor_angle2",
        sign="both",
    ),
    "conductivity_tensor_angle3": Field(
        units="degree",
        shape="layer_face",
        long_name="Roll rotation of the hydraulic conductivity tensor around its first axis",
        quantity="angle",
        label="K tensor angle 3",
        reduction="mean",
        cell_methods="area: mean",
        derived_by="core",
        csdms="subsurface_water__hydraulic_conductivity_tensor_angle3",
        sign="both",
    ),
    "specific_yield": Field(
        units="1",
        shape="layer_face",
        long_name="Drainable specific yield of an unconfined layer",
        quantity="fraction",
        label="Specific yield",
        reduction="mean",
        cell_methods="area: mean",
        derived_by="core",
        csdms="subsurface_water__specific_yield",
    ),
    "specific_storage": Field(
        units="m-1",
        shape="layer_face",
        long_name="Elastic specific storage coefficient per unit thickness",
        quantity="specific_storage",
        label="Specific storage",
        reduction="mean",
        cell_methods="area: mean",
        derived_by="core",
        csdms="subsurface_water__specific_storage_coefficient",
    ),
    "effective_porosity": Field(
        units="1",
        shape="layer_face",
        long_name="Effective kinematic porosity of the porous medium",
        quantity="fraction",
        label="Effective porosity",
        reduction="mean",
        cell_methods="area: mean",
        derived_by="core",
        csdms="subsurface_water__effective_porosity",
    ),
}

# %% the registry of the series
SERIES = {
    "discharge": Series(
        long_name="Streamflow leaving the catchment, a reach, or measured at a gauge",
        units="m3 s-1",
        quantity="flow",
        label="Stream discharge",
        standard_name="water_volume_transport_in_river_channel",
        observed="discharge",
    ),
    "well_flow": Series(
        long_name="Net flow of the wells of the catchment, negative when they pump",
        units="m3 s-1",
        quantity="flow",
        label="Well flow",
        sign="both",
    ),
    "reservoir_storage": Series(
        long_name="Water depth stored in the lumped catchment reservoir",
        units="m",
        quantity="thickness",
        label="Reservoir storage depth",
    ),
    "stage": Series(
        long_name="Water surface altitude of a lake or stream reach",
        units="m",
        quantity="head",
        label="Stage",
        observed="lake_level",
    ),
    "lake_volume": Series(
        long_name="Water volume held by the lake",
        units="m3",
        quantity="volume",
        label="Lake volume",
    ),
    "lake_area": Series(
        long_name="Free water surface area of the lake",
        units="m2",
        quantity="area",
        label="Lake area",
    ),
    "aquifer_to_lake": Series(
        long_name="Groundwater flux from the aquifer into the lake through its bed and banks",
        units="m3 s-1",
        quantity="flow",
        label="Aquifer to lake flow",
        sign="both",
    ),
    "lake_bed_vertical_exchange": Series(
        long_name="Vertical groundwater flux entering the lake through its submerged bed",
        units="m3 s-1",
        quantity="flow",
        label="Lake-bed vertical exchange",
        sign="both",
    ),
    "rainfall": Series(
        long_name="Direct rainfall volumetric inflow on the free water of the lake",
        units="m3 s-1",
        quantity="flow",
        label="Lake rainfall",
    ),
    "evaporation": Series(
        long_name="Evaporation volumetric outflow from the free water of the lake",
        units="m3 s-1",
        quantity="flow",
        label="Lake evaporation",
    ),
    "runoff": Series(
        long_name="Overland runoff volumetric inflow entering the lake or stream reach",
        units="m3 s-1",
        quantity="flow",
        label="Runoff inflow",
    ),
    "inflow": Series(
        long_name="Prescribed external volumetric inflow into the lake",
        units="m3 s-1",
        quantity="flow",
        label="Lake inflow",
    ),
    "withdrawal": Series(
        long_name="Water volume rate withdrawn from the lake",
        units="m3 s-1",
        quantity="flow",
        label="Lake withdrawal",
    ),
    "external_outflow": Series(
        long_name="Volumetric outflow leaving the lake or stream reach out of the model",
        units="m3 s-1",
        quantity="flow",
        label="External outflow",
    ),
    "external_inflow": Series(
        long_name="Prescribed volumetric inflow entering a stream reach from outside the model",
        units="m3 s-1",
        quantity="flow",
        label="External inflow",
    ),
    "outlet_outflow": Series(
        long_name="Volumetric outflow routed through a lake outlet structure",
        units="m3 s-1",
        quantity="flow",
        label="Outlet outflow",
    ),
    "gate_outflow": Series(
        long_name="Part of the outlet outflow of a lake that its gates let out",
        units="m3 s-1",
        quantity="flow",
        label="Gate outflow",
    ),
    "outlet_inflow": Series(
        long_name="Volumetric inflow entering a lake from an upstream lake outlet",
        units="m3 s-1",
        quantity="flow",
        label="Outlet inflow",
    ),
    "to_mover": Series(
        long_name="Volumetric flow forwarded to the water mover by a lake or stream reach",
        units="m3 s-1",
        quantity="flow",
        label="Flow to mover",
    ),
    "from_mover": Series(
        long_name="Volumetric flow received from the water mover by a lake or stream reach",
        units="m3 s-1",
        quantity="flow",
        label="Flow from mover",
    ),
    "lake_storage": Series(
        long_name="Storage rate term of the lake balance (negative when lake volume rises)",
        units="m3 s-1",
        quantity="flow",
        label="Lake storage rate",
        sign="both",
    ),
    "cutoff_wall_flow": Series(
        long_name="Groundwater flow across a lake cutoff wall, positive outward from the lake",
        units="m3 s-1",
        quantity="flow",
        label="Cutoff-wall flow",
        sign="both",
    ),
    "groundwater_level": Series(
        long_name="Groundwater hydraulic head at an observation piezometer",
        units="m",
        quantity="head",
        label="Groundwater level",
        observed="groundwater_level",
    ),
    "reach_depth": Series(
        long_name="Water depth above the streambed in a stream reach",
        units="m",
        quantity="depth",
        label="Reach depth",
    ),
    "aquifer_to_stream": Series(
        long_name="Groundwater flux from the aquifer into a stream reach through its bed",
        units="m3 s-1",
        quantity="flow",
        label="Aquifer to stream flow",
        sign="both",
    ),
}
