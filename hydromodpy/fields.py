"""The one description of every field a run stores, and of the station series it writes.

A solver writes a field by its name in `FIELDS`, so a reader of the run finds where the
field sits in fields.zarr, its units, its axes and its CF attributes in this one place.
The name is written here only. The budget terms carry the sign rule of the solver:
positive when water enters the aquifer, negative when it leaves it.
"""

from __future__ import annotations

from dataclasses import dataclass

BUDGET_SIGN_RULE = "positive enters the aquifer, negative leaves it"
"""Sign of every `budget/*` field, written as the `sign_convention` attribute."""

NOT_AQUIFER_TERMS = frozenset({"mover", "stream_to_mover", "lake_to_mover"})
"""Budget terms between two boundary packages, so no aquifer sign applies."""

DIMENSIONS = {
    "time_layer_face": ("time", "layer", "face"),
    "time_face": ("time", "face"),
    "layer_face": ("layer", "face"),
    "face": ("face",),
    "particles": ("particle", "track_step"),
    "time_connection": ("time", "connection"),
    "connection_pair": ("connection", "two"),
}
"""Axis names of each shape of field."""


@dataclass(frozen=True)
class Field:
    """One stored field: where it sits in fields.zarr, its units, axes and CF attributes."""

    path: str
    units: str
    shape: str
    long_name: str
    quantity: str
    label: str
    standard_name: str = ""
    cell_methods: str = "time: point area: mean"
    derived_by: str = "solver"
    csdms: str = ""
    description: str = ""
    valid_min: float | None = None
    valid_max: float | None = None
    sign: str | None = None
    log: bool | None = None
    observed: str | None = None
    classes: tuple[tuple[int, str], ...] = ()
    stored_at: str = "extract"
    grid_mapping: str = "crs"


@dataclass(frozen=True)
class Series:
    """One station series of timeseries.parquet (no Zarr array)."""

    long_name: str
    units: str
    quantity: str
    label: str
    shape: str = "time"
    standard_name: str = ""
    description: str = ""
    sign: str | None = None
    log: bool | None = None
    observed: str | None = None
    classes: tuple[tuple[int, str], ...] = ()


def budget_field(term: str) -> str:
    """The field name of a budget term (`drain` -> `drain`), or KeyError when unknown."""
    if term in FIELDS and FIELDS[term].path == f"budget/{term}":
        return term
    raise KeyError(term)


def cf_attributes(name: str) -> dict[str, object]:
    """The CF attributes of a field, as they are written on its Zarr array."""
    f = FIELDS[name]
    attrs: dict[str, object] = {"long_name": f.long_name, "units": f.units}
    if f.standard_name:
        attrs["standard_name"] = f.standard_name
    attrs["cell_methods"] = f.cell_methods
    attrs["grid_mapping"] = f.grid_mapping
    attrs["coordinates"] = " ".join(DIMENSIONS[f.shape])
    if f.csdms:
        attrs["csdms_standard_name"] = f.csdms
    if f.valid_min is not None:
        attrs["valid_min"] = f.valid_min
    if f.valid_max is not None:
        attrs["valid_max"] = f.valid_max
    if f.path.startswith("budget/") and name not in NOT_AQUIFER_TERMS:
        attrs["sign_convention"] = BUDGET_SIGN_RULE
    if "face" in DIMENSIONS[f.shape]:
        attrs["mesh"] = "mesh/topology"
        attrs["location"] = "face"
    return attrs


FIELDS = {
    "head": Field(
        path="head",
        units="m",
        shape="time_layer_face",
        long_name="Groundwater head (per layer and UGRID face)",
        quantity="head",
        label="Hydraulic head",
        csdms="subsurface_water__hydraulic_head",
    ),
    "concentration": Field(
        path="concentration",
        units="kg m-3",
        shape="time_layer_face",
        long_name="Solute mass concentration in groundwater",
        quantity="concentration",
        label="Concentration",
        csdms="subsurface_water__mass_concentration",
        valid_min=0.0,
    ),
    "face_flow": Field(
        path="face_flow",
        units="m3 s-1",
        shape="time_connection",
        long_name="Volume flow from the first to the second cell of each connection, mean of the steps of each saved period",
        quantity="flow",
        label="Face flow",
        cell_methods="time: mean",
        csdms="subsurface_water__volume_flux",
        sign="both",
    ),
    "connection_cells": Field(
        path="connection_cells",
        units="1",
        shape="connection_pair",
        long_name="Flat index (layer x faces + face) of the two cells of each connection, the smaller first",
        quantity="index",
        label="Connection cells",
        cell_methods="area: point",
        csdms="model_grid_cell__index",
    ),
    "saturation": Field(
        path="saturation",
        units="1",
        shape="time_layer_face",
        long_name="Saturated fraction of the cell thickness",
        quantity="fraction",
        label="Saturation",
        cell_methods="time: mean",
        valid_min=0.0,
        valid_max=1.0,
    ),
    "specific_discharge_x": Field(
        path="specific_discharge/x",
        units="m s-1",
        shape="time_layer_face",
        long_name="Specific discharge (Darcy flux) at the cell centre, easting component",
        quantity="velocity",
        label="Specific discharge x",
        cell_methods="time: mean",
        sign="both",
    ),
    "specific_discharge_y": Field(
        path="specific_discharge/y",
        units="m s-1",
        shape="time_layer_face",
        long_name="Specific discharge (Darcy flux) at the cell centre, northing component",
        quantity="velocity",
        label="Specific discharge y",
        cell_methods="time: mean",
        sign="both",
    ),
    "specific_discharge_z": Field(
        path="specific_discharge/z",
        units="m s-1",
        shape="time_layer_face",
        long_name="Specific discharge (Darcy flux) at the cell centre, upward component",
        quantity="velocity",
        label="Specific discharge z",
        cell_methods="time: mean",
        sign="both",
    ),
    "watertable_elevation": Field(
        path="derived/watertable_elevation",
        units="m",
        shape="time_face",
        long_name="Altitude of the water table (topmost saturated layer)",
        quantity="head",
        label="Water-table elevation",
        derived_by="core",
        csdms="subsurface_water_top_surface__elevation",
    ),
    "watertable_depth": Field(
        path="derived/watertable_depth",
        units="m",
        shape="time_face",
        long_name="Depth of the water table below land surface",
        quantity="depth",
        label="Water-table depth",
        standard_name="water_table_depth",
        derived_by="core",
        csdms="subsurface_water_top_surface__depth",
        valid_min=0.0,
    ),
    "seepage_mask": Field(
        path="derived/seepage_mask",
        units="1",
        shape="time_face",
        long_name="Binary mask of seepage cells (1 where water table outcrops)",
        quantity="category",
        label="Seepage mask",
        cell_methods="time: point area: maximum",
        derived_by="core",
        csdms="subsurface_water__seepage_binary_indicator",
        valid_min=0.0,
        valid_max=1.0,
        classes=((0, "no seepage"), (1, "seepage")),
    ),
    "recharge": Field(
        path="budget/recharge",
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Groundwater recharge volumetric flux (positive enters the aquifer)",
        quantity="cell_flow",
        label="Recharge",
        cell_methods="time: mean area: mean",
        csdms="subsurface_water__recharge_volume_flux",
        sign="positive",
    ),
    "drain": Field(
        path="budget/drain",
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Groundwater flux to drains (negative leaves the aquifer)",
        quantity="cell_flow",
        label="Drain flow",
        cell_methods="time: mean area: mean",
        csdms="subsurface_water__drain_volume_flux",
        sign="negative",
    ),
    "drain_to_mover": Field(
        path="budget/drain_to_mover",
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Drain flux handed to the water mover (negative leaves the aquifer)",
        quantity="cell_flow",
        label="Drain to mover",
        cell_methods="time: mean area: mean",
        csdms="subsurface_water__drain_volume_flux",
        sign="negative",
    ),
    "storage": Field(
        path="budget/storage",
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Storage term of the cell water balance (positive enters the aquifer from storage)",
        quantity="cell_flow",
        label="Storage flow",
        cell_methods="time: mean area: mean",
        csdms="subsurface_water__storage_volume_flux",
    ),
    "storage_ss": Field(
        path="budget/storage_ss",
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Specific-storage term of the cell water balance (MODFLOW 6, positive enters the aquifer from storage)",
        quantity="cell_flow",
        label="Elastic storage flow",
        cell_methods="time: mean area: mean",
        csdms="subsurface_water__specific_storage_volume_flux",
    ),
    "storage_sy": Field(
        path="budget/storage_sy",
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Specific-yield term of the cell water balance (MODFLOW 6, positive enters the aquifer from storage)",
        quantity="cell_flow",
        label="Yield storage flow",
        cell_methods="time: mean area: mean",
        csdms="subsurface_water__specific_yield_volume_flux",
    ),
    "evapotranspiration": Field(
        path="budget/evapotranspiration",
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Evapotranspiration flux drawn from the aquifer (negative leaves the aquifer)",
        quantity="cell_flow",
        label="Evapotranspiration",
        cell_methods="time: mean area: mean",
        csdms="subsurface_water__evapotranspiration_volume_flux",
        sign="negative",
    ),
    "general_head": Field(
        path="budget/general_head",
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Flux across general-head boundary cells (positive enters the aquifer)",
        quantity="cell_flow",
        label="General-head flow",
        cell_methods="time: mean area: mean",
        csdms="subsurface_water__general_head_volume_flux",
    ),
    "lake_to_mover": Field(
        path="budget/lake_to_mover",
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Lake outflow handed to the water mover, as MODFLOW 6 signs the record",
        quantity="cell_flow",
        label="Lake to mover",
        cell_methods="time: mean area: mean",
        csdms="subsurface_water__lake_to_mover_volume_flux",
    ),
    "stream_to_mover": Field(
        path="budget/stream_to_mover",
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Stream outflow handed to the water mover, as MODFLOW 6 signs the record",
        quantity="cell_flow",
        label="Stream to mover",
        cell_methods="time: mean area: mean",
        csdms="subsurface_water__stream_to_mover_volume_flux",
    ),
    "mover": Field(
        path="budget/mover",
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Flux of the water mover package, as MODFLOW 6 signs the record",
        quantity="cell_flow",
        label="Mover flow",
        cell_methods="time: mean area: mean",
        csdms="subsurface_water__mover_volume_flux",
    ),
    "outflow_drain": Field(
        path="derived/outflow_drain",
        units="m3 s-1",
        shape="time_face",
        long_name="Positive groundwater outflow to drains summed over layers",
        quantity="cell_flow",
        label="Drain outflow",
        cell_methods="time: mean area: sum",
        derived_by="core",
        csdms="subsurface_water__outflow_volume_flux",
        sign="positive",
    ),
    "release_flux": Field(
        path="derived/release_flux",
        units="m3 s-1",
        shape="time_face",
        long_name="Positive groundwater release flux to drains or land surface",
        quantity="cell_flow",
        label="Release flux",
        cell_methods="time: mean area: sum",
        derived_by="core",
        csdms="subsurface_water__release_volume_flux",
        sign="positive",
    ),
    "drain_accumulation_flux": Field(
        path="derived/drain_accumulation_flux",
        units="m3 s-1",
        shape="time_face",
        long_name="Drain outflow accumulated along the drainage network",
        quantity="flow",
        label="Accumulated drain flow",
        cell_methods="time: mean area: sum",
        derived_by="core",
        csdms="subsurface_water__accumulation_volume_flux",
        sign="positive",
        log=True,
    ),
    "release_accumulation_flux": Field(
        path="derived/release_accumulation_flux",
        units="m3 s-1",
        shape="time_face",
        long_name="Groundwater release flux accumulated along surface drainage paths",
        quantity="flow",
        label="Accumulated release flow",
        cell_methods="time: mean area: sum",
        derived_by="core",
        csdms="subsurface_water__release_accumulation_volume_flux",
        sign="positive",
        log=True,
    ),
    "budget_flux_per_area": Field(
        path="derived/budget_flux_per_area",
        units="m s-1",
        shape="time_face",
        long_name="One budget term (drain, else recharge) summed over layers per unit cell area, signed as the term",
        quantity="flux_per_area",
        label="Budget flux per area",
        cell_methods="time: mean area: mean",
        derived_by="core",
        csdms="subsurface_water__budget_unit_area_volume_flux",
    ),
    "concentration_seepage": Field(
        path="derived/concentration_seepage",
        units="kg m-3",
        shape="time_face",
        long_name="Solute concentration at seepage cells, NaN elsewhere",
        quantity="concentration",
        label="Seepage concentration",
        derived_by="core",
        csdms="subsurface_water__seepage_mass_concentration",
        valid_min=0.0,
    ),
    "mass_seepage": Field(
        path="derived/mass_seepage",
        units="kg s-1",
        shape="time_face",
        long_name="Solute mass flux at seepage cells (seepage concentration times drain outflow)",
        quantity="mass_flux",
        label="Seepage mass flux",
        cell_methods="time: mean area: mean",
        derived_by="core",
        csdms="subsurface_water__seepage_mass_flux",
    ),
    "mass_seepage_running_sum": Field(
        path="derived/mass_seepage_running_sum",
        units="kg s-1",
        shape="time_face",
        long_name="Running sum over the time steps of the solute mass flux at seepage cells, not a mass",
        quantity="mass_flux",
        label="Cumulated seepage mass flux",
        cell_methods="time: mean area: mean",
        derived_by="core",
        csdms="subsurface_water__seepage_accumulated_mass_flux",
    ),
    "river": Field(
        path="budget/river",
        units="m3 s-1",
        shape="time_layer_face",
        long_name="River leakage flux (positive enters the aquifer)",
        quantity="cell_flow",
        label="River leakage",
        cell_methods="time: mean area: mean",
        csdms="subsurface_water__river_exchange_volume_flux",
    ),
    "well": Field(
        path="budget/well",
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Well withdrawal or injection flux (positive enters the aquifer)",
        quantity="cell_flow",
        label="Well flow",
        cell_methods="time: mean area: mean",
        csdms="subsurface_water__well_volume_flux",
    ),
    "stream": Field(
        path="budget/stream",
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Streambed leakage flux exchanged with the SFR network (positive enters the aquifer)",
        quantity="cell_flow",
        label="Stream leakage",
        cell_methods="time: mean area: mean",
        csdms="subsurface_water__stream_exchange_volume_flux",
    ),
    "lake": Field(
        path="budget/lake",
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Lakebed leakage flux exchanged with the LAK package (positive enters the aquifer)",
        quantity="cell_flow",
        label="Lake leakage",
        cell_methods="time: mean area: mean",
        csdms="subsurface_water__lake_exchange_volume_flux",
    ),
    "constant_head": Field(
        path="budget/constant_head",
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Flux across constant-head cells (positive enters the aquifer)",
        quantity="cell_flow",
        label="Constant-head flow",
        cell_methods="time: mean area: mean",
        csdms="subsurface_water__constant_head_volume_flux",
    ),
    "constant_head_stream": Field(
        path="budget/constant_head_stream",
        units="m3 s-1",
        shape="time_layer_face",
        long_name="Flux across the constant-head cells that carry the stream role (positive enters the aquifer), zero elsewhere",
        quantity="cell_flow",
        label="Stream constant-head flow",
        cell_methods="time: mean area: mean",
        csdms="subsurface_water__stream_constant_head_volume_flux",
    ),
    "surface_excess": Field(
        path="budget/surface_excess",
        units="m3 s-1",
        shape="time_face",
        long_name="Saturation-excess flux at the land surface (negative leaves the aquifer)",
        quantity="cell_flow",
        label="Surface excess",
        cell_methods="time: mean area: mean",
        csdms="land_surface__saturation_excess_volume_flux",
        sign="negative",
    ),
    "topography": Field(
        path="mesh/topography",
        units="m",
        shape="face",
        long_name="Land surface elevation at mesh faces",
        quantity="elevation",
        label="Land surface elevation",
        standard_name="surface_altitude",
        cell_methods="area: mean",
        derived_by="core",
        csdms="land_surface__elevation",
        stored_at="prepare_solver",
    ),
    "streambed_top": Field(
        path="mesh/streambed_top",
        units="m",
        shape="face",
        long_name="SFR streambed top elevation, NaN where no reach",
        quantity="elevation",
        label="Streambed top",
        standard_name="altitude",
        cell_methods="area: point",
        csdms="channel_bottom_water-sediment__elevation",
    ),
    "streambed_connection": Field(
        path="mesh/streambed_connection",
        units="m",
        shape="face",
        long_name="Head below which an SFR reach disconnects from the aquifer (rtp - streambed thickness), NaN where no reach",
        quantity="elevation",
        label="Streambed disconnection head",
        standard_name="altitude",
        cell_methods="area: point",
        csdms="channel_bottom_water-sediment__elevation",
    ),
    "layer_thickness": Field(
        path="mesh/layer_thickness",
        units="m",
        shape="layer_face",
        long_name="Layer thickness at mesh faces",
        quantity="thickness",
        label="Layer thickness",
        standard_name="cell_thickness",
        cell_methods="area: mean",
        derived_by="core",
        csdms="subsurface_layer__thickness",
        valid_min=0.0,
    ),
    "idomain": Field(
        path="mesh/idomain",
        units="1",
        shape="layer_face",
        long_name="Cell activity of the layered model: 1 active, 0 inactive, -1 pass-through",
        quantity="category",
        label="Cell activity",
        cell_methods="area: point",
        csdms="subsurface_layer__activity_indicator",
        valid_min=-1.0,
        valid_max=1.0,
        classes=((-1, "pass-through"), (0, "inactive"), (1, "active")),
    ),
    "hydraulic_conductivity": Field(
        path="derived/hydraulic_conductivity",
        units="m s-1",
        shape="layer_face",
        long_name="Saturated hydraulic conductivity",
        quantity="conductivity",
        label="Hydraulic conductivity",
        cell_methods="area: mean",
        derived_by="core",
        csdms="subsurface_water__hydraulic_conductivity",
        valid_min=0.0,
    ),
    "hydraulic_conductivity_k22": Field(
        path="derived/hydraulic_conductivity_k22",
        units="m s-1",
        shape="layer_face",
        long_name="Hydraulic conductivity along the second axis of the K tensor (MODFLOW 6 K22)",
        quantity="conductivity",
        label="Conductivity K22",
        cell_methods="area: mean",
        derived_by="core",
        csdms="subsurface_water__hydraulic_conductivity_second_axis",
        valid_min=0.0,
    ),
    "hydraulic_conductivity_k33": Field(
        path="derived/hydraulic_conductivity_k33",
        units="m s-1",
        shape="layer_face",
        long_name="Hydraulic conductivity along the third axis of the K tensor, vertical when the tensor is not tilted (MODFLOW 6 K33)",
        quantity="conductivity",
        label="Conductivity K33",
        cell_methods="area: mean",
        derived_by="core",
        csdms="subsurface_water__hydraulic_conductivity_third_axis",
        valid_min=0.0,
    ),
    "conductivity_tensor_angle1": Field(
        path="derived/conductivity_tensor_angle1",
        units="degree",
        shape="layer_face",
        long_name="Turn of the first K axis from east towards north (MODFLOW 6 ANGLE1)",
        quantity="azimuth",
        label="K tensor angle 1",
        cell_methods="area: mean",
        derived_by="core",
        csdms="subsurface_water__hydraulic_conductivity_tensor_angle1",
    ),
    "conductivity_tensor_angle2": Field(
        path="derived/conductivity_tensor_angle2",
        units="degree",
        shape="layer_face",
        long_name="Rise of the first K axis above the horizontal (MODFLOW 6 ANGLE2)",
        quantity="angle",
        label="K tensor angle 2",
        cell_methods="area: mean",
        derived_by="core",
        csdms="subsurface_water__hydraulic_conductivity_tensor_angle2",
        sign="both",
    ),
    "conductivity_tensor_angle3": Field(
        path="derived/conductivity_tensor_angle3",
        units="degree",
        shape="layer_face",
        long_name="Rotation of the K tensor about its first axis (MODFLOW 6 ANGLE3)",
        quantity="angle",
        label="K tensor angle 3",
        cell_methods="area: mean",
        derived_by="core",
        csdms="subsurface_water__hydraulic_conductivity_tensor_angle3",
        sign="both",
    ),
    "specific_yield": Field(
        path="derived/specific_yield",
        units="1",
        shape="layer_face",
        long_name="Specific yield (unconfined storage coefficient)",
        quantity="fraction",
        label="Specific yield",
        cell_methods="area: mean",
        derived_by="core",
        csdms="subsurface_water__specific_yield",
        valid_min=0.0,
        valid_max=1.0,
    ),
    "specific_storage": Field(
        path="derived/specific_storage",
        units="m-1",
        shape="layer_face",
        long_name="Specific storage (confined storage coefficient)",
        quantity="specific_storage",
        label="Specific storage",
        cell_methods="area: mean",
        derived_by="core",
        csdms="subsurface_water__specific_storage_coefficient",
        valid_min=0.0,
    ),
    "porosity": Field(
        path="derived/porosity",
        units="1",
        shape="layer_face",
        long_name="Effective porosity of the porous medium",
        quantity="fraction",
        label="Effective porosity",
        cell_methods="area: mean",
        derived_by="core",
        csdms="subsurface_water__effective_porosity",
        valid_min=0.0,
        valid_max=1.0,
    ),
}
SERIES = {
    "discharge": Series(
        long_name="Water leaving the aquifer, summed over the catchment",
        units="m3 s-1",
        quantity="flow",
        label="Catchment discharge",
        standard_name="water_volume_transport_in_river_channel",
        observed="discharge",
    ),
    "well_pumping": Series(
        long_name="Well pumping, summed over the catchment",
        units="m3 s-1",
        quantity="flow",
        label="Well pumping",
    ),
    "reservoir_storage": Series(
        long_name="Depth of water stored in the lumped reservoir of the catchment",
        units="m",
        quantity="thickness",
        label="Reservoir storage depth",
    ),
    "stage": Series(
        long_name="Water level of a lake or a stream reach",
        units="m",
        quantity="head",
        label="Stage",
    ),
    "volume": Series(
        long_name="Water volume held by the lake",
        units="m3",
        quantity="volume",
        label="Lake volume",
    ),
    "surface_area": Series(
        long_name="Surface of the free water of the lake",
        units="m2",
        quantity="area",
        label="Lake surface area",
    ),
    "gwf_exchange": Series(
        long_name="Water the aquifer gives the lake through its bed",
        units="m3 s-1",
        quantity="flow",
        label="Aquifer-lake exchange",
        sign="both",
    ),
    "lake_bed_vertical_exchange": Series(
        long_name="Vertical exchange through the lake bed",
        units="m3 s-1",
        quantity="flow",
        label="Lake-bed exchange",
        sign="both",
    ),
    "rainfall": Series(
        long_name="Rainfall on the free water of the lake",
        units="m3 s-1",
        quantity="flow",
        label="Lake rainfall",
    ),
    "evaporation": Series(
        long_name="Evaporation from the free water of the lake",
        units="m3 s-1",
        quantity="flow",
        label="Lake evaporation",
    ),
    "runoff": Series(
        long_name="Inland runoff the lake or the reach receives",
        units="m3 s-1",
        quantity="flow",
        label="Runoff inflow",
    ),
    "inflow": Series(
        long_name="Inflow declared for the lake",
        units="m3 s-1",
        quantity="flow",
        label="Lake inflow",
    ),
    "withdrawal": Series(
        long_name="Water withdrawn from the lake",
        units="m3 s-1",
        quantity="flow",
        label="Lake withdrawal",
    ),
    "ext_outflow": Series(
        long_name="Outflow the lake or the reach gives outside the model",
        units="m3 s-1",
        quantity="flow",
        label="External outflow",
    ),
    "outlet": Series(
        long_name="Outflow routed through the lake outlet",
        units="m3 s-1",
        quantity="flow",
        label="Outlet outflow",
    ),
    "outlet_inflow": Series(
        long_name="Water the outlet of the lake receives from it",
        units="m3 s-1",
        quantity="flow",
        label="Outlet inflow",
    ),
    "to_mvr": Series(
        long_name="Water forwarded to a mover by the lake or the reach",
        units="m3 s-1",
        quantity="flow",
        label="Flow to mover",
    ),
    "from_mvr": Series(
        long_name="Water received from a mover by the lake or the reach",
        units="m3 s-1",
        quantity="flow",
        label="Flow from mover",
    ),
    "lak_connection": Series(
        long_name="Exchange between two connected lakes",
        units="m3 s-1",
        quantity="flow",
        label="Lake-lake exchange",
        sign="both",
    ),
    "lake_storage": Series(
        long_name="Storage term of the lake water balance, negative when the lake volume rises and positive when it falls, the sign of the MODFLOW 6 LAK storage observation",
        units="m3 s-1",
        quantity="flow",
        label="Lake storage flow",
        sign="both",
    ),
    "cutoff_wall_flow": Series(
        long_name="Flow through the cutoff wall of a lake, positive from the lake side to the downstream side",
        units="m3 s-1",
        quantity="flow",
        label="Cutoff-wall flow",
        sign="both",
    ),
    "groundwater_level": Series(
        long_name="Simulated series at a station whose observed record is a groundwater level, written under the name of that record",
        units="m",
        quantity="head",
        label="Groundwater level",
        observed="groundwater_level",
    ),
    "groundwater_depth": Series(
        long_name="Simulated head at a station whose observed record is a groundwater depth, written under the name of that record",
        units="m",
        quantity="depth",
        label="Groundwater depth",
        observed="groundwater_depth",
    ),
    "water_level": Series(
        long_name="Simulated discharge at a stage gauge, a station whose observed record is a river water level, written under the name of that record",
        units="m3 s-1",
        quantity="flow",
        label="Discharge at stage gauge",
    ),
    "lake_level": Series(
        long_name="Simulated series at a station whose observed record is a lake level, written under the name of that record",
        units="m",
        quantity="head",
        label="Lake level",
        observed="lake_level",
    ),
    "depth": Series(
        long_name="Water depth of a stream reach",
        units="m",
        quantity="depth",
        label="Reach water depth",
    ),
    "downstream_flow": Series(
        long_name="Flow a downstream reach receives from this one",
        units="m3 s-1",
        quantity="flow",
        label="Downstream flow",
    ),
    "ext_inflow": Series(
        long_name="Inflow the reach reads from outside the model",
        units="m3 s-1",
        quantity="flow",
        label="External inflow",
    ),
    "gw_exchange": Series(
        long_name="Water exchanged between the aquifer and the reach",
        units="m3 s-1",
        quantity="flow",
        label="Aquifer-reach exchange",
        sign="both",
    ),
}
