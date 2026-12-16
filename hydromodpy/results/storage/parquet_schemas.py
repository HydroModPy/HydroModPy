"""PyArrow schemas for every per-simulation Parquet file.

One declared :class:`pa.Schema` per file under
``runs/<name>/tables.parquet/``: the appended views, and the two tables the
seal writes once (``simulation``, ``parameters``). These schemas are the single source of
truth for column names, Arrow types, nullability, primary keys, and field-level
metadata (units, descriptions, allowed values). The catalog write path casts
incoming records to the matching schema before handing them to
:func:`hydromodpy.results.storage.parquet_io.write_table_atomic`.

Schema-level metadata embeds ``hmp.schema``, ``hmp.schema_version``, ``hmp.pk``
and CF ``Conventions``. Per-field metadata documents the physical unit and a
short description. ``PARQUET_SCHEMA_VERSION`` is ``v3``. A table is read back with
:func:`~hydromodpy.results.storage.parquet_io.read_checked_table`, which refuses a
version outside :data:`PARQUET_VERSIONS`, for a read and for an append alike. A
column this code does not declare is additive: it reads, and an append keeps it.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

import pyarrow as pa

from hydromodpy.core.io.document_version import VersionWindow, check_version

PARQUET_SCHEMA_VERSION: Final[str] = "v3"
"""Current Parquet schema generation. Stored in KV metadata of every file."""

PARQUET_VERSIONS: Final[VersionWindow] = VersionWindow(oldest="v3", current=PARQUET_SCHEMA_VERSION)
"""Versions of a table of a run this code reads."""

PARQUET_CONVENTIONS: Final[str] = "CF-1.11"
"""CF convention version embedded in schema metadata."""

IDENTITY_COLUMNS: Final[frozenset[str]] = frozenset(
    {
        "sim_id",
        "parent_sim_id",
        "attempt_id",
        "session_id",
        "calibrated_by_session_id",
        "created_at",
        "started_at",
        "ended_at",
        "duration_s",
        "valid_from",
        "fetched_at",
        "name",
        "name_stem",
        "version_int",
        "project",
        "case_id",
        "rel_dir",
        "attempt",
        "config_source",
        "hydromodpy_version",
        "site_fingerprint",
        "mesh_hash",
        "code_reproducible",
        "volume_closure_factor",
    }
)
"""Columns that carry an identity, a clock or a name, never a quantity.

The value digests of a seal read every floating column of every table except
these. The list is the one ``refhash/1`` excludes, one set because a digest
skips a column by its name whatever table holds it. ``volume_closure_factor``
scales the forcing a run reads, so a factor that moves already moves its fields.
"""

CLOCK_ROWS: Final[tuple[tuple[str, str, str], ...]] = (
    ("metrics", "metric", "flow_solve_time_seconds"),
)
"""Rows that carry a wall clock, as (table, column, value); no value digest reads them."""


def _schema_metadata(
    name: str,
    *,
    pk: Iterable[str],
    extra: dict[str, str] | None = None,
) -> dict[bytes, bytes]:
    """Build the bytes-keyed metadata dict pyarrow expects on a schema."""
    payload: dict[str, str] = {
        "hmp.schema": name,
        "hmp.schema_version": PARQUET_SCHEMA_VERSION,
        "hmp.pk": ",".join(pk),
        "Conventions": PARQUET_CONVENTIONS,
    }
    if extra:
        payload.update(extra)
    return {k.encode("utf-8"): v.encode("utf-8") for k, v in payload.items()}


_STR = pa.string()
_F64 = pa.float64()
_I32 = pa.int32()
_I64 = pa.int64()
_BOOL = pa.bool_()
_DATE = pa.date32()
_TS = pa.timestamp("ms", tz="UTC")


def _col(
    name: str,
    arrow_type: pa.DataType,
    nullable: bool,
    description: str | None = None,
    *,
    unit: str | None = None,
    allowed: str | None = None,
) -> pa.Field:
    """Build one column with its unit, allowed values and description as field metadata."""
    payload = {"unit": unit, "allowed": allowed, "description": description}
    metadata = {k.encode("utf-8"): v.encode("utf-8") for k, v in payload.items() if v is not None}
    return pa.field(name, arrow_type, nullable=nullable, metadata=metadata or None)


def _schema(name: str, *, pk: tuple[str, ...], columns: list[pa.Field]) -> pa.Schema:
    """Build the schema of one table, its name and primary key in the metadata."""
    return pa.schema(columns, metadata=_schema_metadata(name, pk=pk))


TIMESERIES_SCHEMA: Final[pa.Schema] = _schema(
    "timeseries",
    pk=("sim_id", "station_id", "variable", "source", "timestep"),
    columns=[
        _col("sim_id", _STR, False),
        _col(
            "station_id",
            _STR,
            False,
            "Gauge id, reach_id of sfr_reaches for a stream reach, or catchment for the whole catchment",
        ),
        _col("variable", _STR, False, "Physical variable name, the same for both sources"),
        _col(
            "source",
            _STR,
            False,
            "Where the value comes from: the run or a measurement",
            allowed="simulated|observed",
        ),
        _col("component", _STR, True, "Optional sub-component label"),
        _col("timestep", _I64, False, "Integer time index, zero-based"),
        _col("time", _TS, True, "Calendar time in UTC"),
        _col("value", _F64, False, "Observed or simulated value"),
        _col("unit", _STR, True, "Unit of the value, in udunits spelling"),
    ],
)
"""Per-simulation timeseries observations and outputs."""


BUDGETS_SCHEMA: Final[pa.Schema] = _schema(
    "budgets",
    pk=("sim_id", "timestep", "zone_id", "component"),
    columns=[
        _col("sim_id", _STR, False),
        _col("timestep", _I64, False, "Integer time index"),
        _col(
            "zone_id",
            _STR,
            False,
            "Area the row sums: catchment, domain, or sfr:<network> for the exchange of one stream network",
        ),
        _col("component", _STR, False, "Budget component name (e.g. recharge, drain)"),
        _col("flux_in", _F64, True, "Inflow flux", unit="m3 s-1"),
        _col("flux_out", _F64, True, "Outflow flux", unit="m3 s-1"),
        _col("unit", _STR, True, "Flux unit"),
    ],
)
"""Per-simulation water budget per zone and component."""


MASS_BALANCE_SCHEMA: Final[pa.Schema] = _schema(
    "mass_balance",
    pk=("sim_id", "timestep", "quantity"),
    columns=[
        _col("sim_id", _STR, False),
        _col("timestep", _I64, False, "Integer time index"),
        _col(
            "quantity",
            _STR,
            False,
            "Balanced quantity: 'water' (GWF volume budget) or 'solute' (GWT mass budget)",
        ),
        _col(
            "total_in",
            _F64,
            True,
            "Total inflow; per-row unit in the 'unit' column (m3/s for water, mass/s for solute)",
        ),
        _col(
            "total_out",
            _F64,
            True,
            "Total outflow; per-row unit in the 'unit' column (m3/s for water, mass/s for solute)",
        ),
        _col(
            "storage_in",
            _F64,
            True,
            "Rate the storage releases into the system (STORAGE terms under IN); per-row unit in the 'unit' column",
        ),
        _col(
            "storage_out",
            _F64,
            True,
            "Rate the storage takes from the system (STORAGE terms under OUT); per-row unit in the 'unit' column",
        ),
        _col(
            "percent_error",
            _F64,
            True,
            "Mass balance residual, expressed in percent",
            unit="percent",
        ),
        _col("unit", _STR, True, "Flux unit for *_in and *_out columns"),
    ],
)
"""Per-simulation global mass balance summary (water and solute budgets)."""


METRICS_SCHEMA: Final[pa.Schema] = _schema(
    "metrics",
    pk=("sim_id", "station_id", "variable", "metric", "window_name"),
    columns=[
        _col("sim_id", _STR, False),
        _col("station_id", _STR, True, "Station the metric refers to, when applicable"),
        _col("variable", _STR, True, "Variable the metric refers to"),
        _col("metric", _STR, False, "Metric name (NSE, KGE, RMSE, ...)"),
        _col("value", _F64, True, "Numerical metric value, null when it cannot be computed"),
        _col(
            "window_name",
            _STR,
            True,
            "Name of the period, 'metrics' for [metrics] window; null on a number of the run itself",
        ),
        _col(
            "window_role",
            _STR,
            True,
            "What the period is for; another word reads as it is",
            allowed="calibration|validation|evaluation",
        ),
        _col("window_start", _DATE, True, "First day of the period"),
        _col("window_end", _DATE, True, "Last day of the period, included"),
        _col("n_samples", _I64, True, "Number of samples used"),
        _col(
            "n_clipped",
            _I64,
            True,
            "Negative values clipped to zero before a log-scale score; null on a metric that never clips",
        ),
        _col(
            "n_sim_nan",
            _I64,
            True,
            "Periods of the window dropped because the simulated value is NaN (a dry cell); null when not counted",
        ),
        _col("metric_rule_version", _STR, True, "Version of the rule of the score"),
        _col("valid_from", _TS, False, "Validity start, UTC"),
    ],
)
"""Per-simulation calibration and validation metrics."""


PARAMETERS_SCHEMA: Final[pa.Schema] = _schema(
    "parameters",
    pk=("sim_id", "param_name", "zone_id"),
    columns=[
        _col("sim_id", _STR, False),
        _col("param_name", _STR, False, "Parameter name as the solver builder knows it"),
        _col(
            "zone_id",
            _STR,
            False,
            "Zone the value applies to, or catchment for a uniform parameter",
        ),
        _col("value", _F64, True, "Numerical parameter value"),
        _col("unit", _STR, True, "Physical unit of the value"),
        _col(
            "parameterization",
            _STR,
            True,
            "How the value was obtained (uniform, zonal, calibrated, ...)",
        ),
        _col("valid_from", _TS, True, "Timestamp the value became current, UTC"),
        _col(
            "origin",
            _STR,
            False,
            "Where the value came from: the file, the site table, a site override, the recipe, or the calibration that promoted this run",
            allowed="declared|site_table|site_override|recipe|calibrated",
        ),
        _col("calibrated", _BOOL, False, "True when a calibration set the value"),
    ],
)
"""Per-run parameter values, one row per parameter and present zone.

Written once at seal time from the :class:`~hydromodpy.results.record.record.RunRecord`,
not appended to during the run, so it is not a Parquet *view*: it stays out of
:data:`VIEW_SCHEMAS` and of ``PARQUET_VIEW_NAMES``.
"""


_CHECK_FIELDS: Final[tuple[pa.Field, ...]] = (
    _col("budget_pct", _F64, True, "Water-budget discrepancy", unit="percent"),
    _col("budget_threshold_pct", _F64, True, "Discrepancy the user accepts", unit="percent"),
    _col("converged", _BOOL, True, "Solver convergence reported by the backend"),
    _col("obs_coverage", _F64, True, "Share of the score window covered by observations"),
    _col("score_window_start", _DATE, True, "First day of the window the run was scored on"),
    _col("score_window_end", _DATE, True, "Last day of the window the run was scored on"),
    _col("n_samples", _I64, True, "Samples the score used"),
    _col("calibrated_by_session_id", _STR, True, "Session that promoted this run"),
    _col("calibrated_by_phase", _STR, True, "Phase of that session"),
    _col("calibrated_by_trial", _I64, True, "Trial of that session"),
    _col(
        "calibrated_by_session_status",
        _STR,
        True,
        "How that session ended",
        allowed="completed|partial|aborted",
    ),
    _col("calibrated_by_window_start", _DATE, True, "First day of the window that session scored"),
    _col("calibrated_by_window_end", _DATE, True, "Last day of the window that session scored"),
    _col("calibrated_by_metric", _STR, True, "Name of the cost of the case of this run"),
    _col("calibrated_by_cost", _F64, True, "Cost of the case of this run at its trial"),
    _col(
        "validities_failed",
        _STR,
        True,
        "Names of the validities that failed, comma separated; null when none",
    ),
    _col("fatal_failed", _BOOL, False, "True when a fatal validity failed"),
    _col(
        "bounds_hit",
        _STR,
        True,
        "Calibrated parameters that sit on a bound, comma separated; null when none",
    ),
    _col("code_reproducible", _BOOL, True, "False for a dirty checkout or an editable install"),
    _col(
        "volume_closure_factor",
        _F64,
        True,
        "Factor that multiplied recharge and runoff; null without a closure",
    ),
    _col(
        "volume_closure_source",
        _STR,
        True,
        "How that factor was set, computed or written; null without a closure",
    ),
)
"""The flattened ``checks`` block of the seal, one column per fact."""


CHECK_COLUMNS: Final[tuple[str, ...]] = tuple(field.name for field in _CHECK_FIELDS)
"""Column names of the flattened ``checks`` block, in order."""


SIMULATION_SCHEMA: Final[pa.Schema] = _schema(
    "simulation",
    pk=("sim_id",),
    columns=[
        _col("sim_id", _STR, False),
        _col("name", _STR, False, "Run name, with its _vN"),
        _col("name_stem", _STR, False),
        _col("version_int", _I32, False),
        _col("project", _STR, False),
        _col("site", _STR, True, "Site name"),
        _col("site_fingerprint", _STR, True),
        _col("recipe", _STR, True, "Recipe of a planned case"),
        _col("case_id", _STR, False),
        _col("rel_dir", _STR, False, "Run directory, relative to the project root"),
        _col("attempt", _I32, False),
        _col("attempt_id", _STR, False),
        _col("solver", _STR, False),
        _col("solver_category", _STR, True),
        _col(
            "status",
            _STR,
            False,
            "Always completed: only a completed run is sealed",
            allowed="completed",
        ),
        _col("flow_regime", _STR, True),
        _col("mesh_topology", _STR, True),
        _col("mesh_hash", _STR, True),
        _col("n_cells", _I64, True),
        _col("n_layers", _I32, True),
        _col("n_timesteps", _I64, True),
        _col("crs_wkt", _STR, True),
        _col("crs_epsg", _I32, True),
        _col("bbox_xmin", _F64, True),
        _col("bbox_ymin", _F64, True),
        _col("bbox_xmax", _F64, True),
        _col("bbox_ymax", _F64, True),
        _col("period_start", _TS, True),
        _col("period_end", _TS, True),
        _col("time_unit", _STR, True),
        _col("config_source", _STR, True),
        _col("parent_sim_id", _STR, True),
        _col("lineage_kind", _STR, True, allowed="rerun|promoted|trial|version|replay|published"),
        _col("session_id", _STR, True),
        _col("hydromodpy_version", _STR, False),
        _col("created_at", _TS, False),
        _col("started_at", _TS, True),
        _col("ended_at", _TS, True),
        _col("duration_s", _F64, True),
        _col("description", _STR, True),
        _col("scientific_objective", _STR, True),
        _col("contact_email", _STR, True),
        _col("doi", _STR, True),
        *_CHECK_FIELDS,
        _col(
            "nse",
            _F64,
            True,
            "NSE at the declared station over the declared window; null without a window",
        ),
        _col("score_station", _STR, True, "Station the headline score was read at"),
        _col("score_variable", _STR, True, "Variable the headline score was read on"),
        _col("metric_rule_version", _STR, True),
    ],
)
"""The one-row index payload of a run, written at seal time from its ``RunRecord``.

What the ``simulations`` index table holds about a run and means outside SQL,
plus the site, the case, the attempt, the flattened ``checks`` and the headline
metric under its rule. Written
for a completed run only: ``status`` is always ``completed``. The site
fingerprint is ``site_fingerprint``, the only one. No label: the label is a function of reading. Not a
Parquet *view* either: one file per run, read back whole by the indexer.
"""


PROVENANCE_SCHEMA: Final[pa.Schema] = _schema(
    "provenance",
    pk=("sim_id", "variable", "source_ref"),
    columns=[
        _col("sim_id", _STR, False),
        _col("variable", _STR, False, "Variable name the record describes"),
        _col(
            "source_type",
            _STR,
            False,
            "Source category",
            allowed="http_api|custom_file|data_manager|derived|cache",
        ),
        _col("source_ref", _STR, False, "Free-form reference (URL or path)"),
        _col("source_sha256", _STR, True, "SHA-256 of the source artifact, hex digest"),
        _col("loader_name", _STR, True, "Loader implementation identifier"),
        _col("loader_version", _STR, True, "Loader semantic version"),
        _col("fetched_at", _TS, True, "Fetch timestamp, UTC"),
        _col("period_start", _TS, True, "Time coverage start"),
        _col("period_end", _TS, True, "Time coverage end"),
        _col("payload_sha256", _STR, True, "SHA-256 of the materialized array payload"),
        _col("n_records", _I64, True, "Cardinality of the materialized payload"),
        _col("stats", _STR, True, "JSON-encoded summary statistics"),
    ],
)
"""Per-simulation provenance records for inputs and derived arrays."""


OBSERVATION_POINTS_SCHEMA: Final[pa.Schema] = _schema(
    "observation_points",
    pk=("sim_id", "station_id"),
    columns=[
        _col("sim_id", _STR, False),
        _col("station_id", _STR, False, "Id of the declared observation point"),
        _col("x", _F64, False, "Easting in the simulation CRS"),
        _col("y", _F64, False, "Northing in the simulation CRS"),
        _col("cell_id", _I32, False, "Zero-based mesh cell holding the point"),
        _col("layer", _I32, False, "Zero-based layer the point is read in"),
        _col("crs_wkt", _STR, False, "CRS of x and y, as WKT or an authority code"),
        _col("crs_epsg", _I32, True, "EPSG code of the CRS when known"),
    ],
)
"""Per-run declared observation points: where the model was probed.

The run directory is the only home of this declaration. Exposing it as a
Parquet *view* rather than as an index table is what makes it survive
``hmp catalog reindex``: the view globs the run directories, so a rebuilt
index finds the points again with the files themselves.
"""


DATA_INVENTORY_SCHEMA: Final[pa.Schema] = _schema(
    "data_inventory",
    pk=("sim_id", "row_kind", "family", "source", "item_id"),
    columns=[
        _col("sim_id", _STR, False),
        _col("row_kind", _STR, False, "One of family, station or well"),
        _col("family", _STR, False, "Data family: hydrometry, recharge, pumping..."),
        _col("source", _STR, False, "Sources of the family, comma separated, or empty"),
        _col("item_id", _STR, False, "Station or well id, empty for a family row"),
        _col("name", _STR, True, "Name of the station or the well when it has one"),
        _col("x", _F64, True, "Easting of a station or a well, in crs_epsg"),
        _col("y", _F64, True, "Northing of a station or a well, in crs_epsg"),
        _col("crs_epsg", _I32, True, "EPSG code of x and y when known"),
        _col("first", _TS, True, "First instant covered, UTC"),
        _col("last", _TS, True, "Last instant covered, UTC"),
        _col("records", _I64, False, "Objects loaded: points and fields, or 1 for a row"),
        _col("mean_value", _F64, True, "Mean recharge in mm/year, or mean pumping flux in unit"),
        _col("unit", _STR, True, "Unit of mean_value"),
    ],
)
"""What a prepare run that draws the catchment card loaded: one row per family, per station and per well.

Only the ``overview`` step of a prepare run with ``[overview]`` writes it. Its page and its counts are read from
this view, so the sealed directory holds every figure the page shows.
"""


SFR_REACHES_SCHEMA: Final[pa.Schema] = _schema(
    "sfr_reaches",
    pk=("sim_id", "reach_id"),
    columns=[
        _col("sim_id", _STR, False),
        _col(
            "reach_id",
            _STR,
            False,
            "Id of the reach, <network_id>:<reach>; its station_id in the timeseries table",
        ),
        _col("network_id", _STR, False, "Id of the SFR network the reach belongs to"),
        _col(
            "reach",
            _I32,
            False,
            "Reach number, from 1 and increasing downstream, as the TOML upstream and downstream lists write it",
        ),
        _col("cell2d", _I32, True, "Mesh cell carrying the reach; null when unconnected"),
        _col("layer", _I32, True, "Zero-based layer the reach exchanges with"),
        _col("rtp", _F64, False, "Streambed top elevation, model length units"),
        _col("rbth", _F64, False, "Streambed thickness; MODFLOW switches connection at rtp - rbth"),
        _col("rlen", _F64, False, "Reach length inside its cell"),
        _col("rwid", _F64, False, "Reach width"),
        _col("rgrd", _F64, False, "Reach gradient, dimensionless"),
        _col("rhk", _F64, False, "Streambed hydraulic conductivity, m/s"),
        _col("manning", _F64, False, "Manning roughness of the reach"),
        _col("strahler", _I32, False, "Strahler order read at the link outlet"),
        _col("ustrf", _F64, False, "Fraction of upstream flow routed into the reach"),
        _col(
            "downstream",
            pa.list_(_I32),
            False,
            "Numbers of the reaches this reach drains into; empty at an outlet",
        ),
    ],
)
"""Resolved geometry of every SFR reach, as written into the MODFLOW package.

The MODFLOW input files are scratch, so without this table a sealed run cannot
say which cell carries which reach, at what bed elevation, nor where the
connection threshold ``rtp - rbth`` sits. Every figure that wants to draw the
streambed reads it here.
"""


SOIL_BUDGET_SCHEMA: Final[pa.Schema] = _schema(
    "soil_budget",
    pk=("sim_id", "column_id", "year"),
    columns=[
        _col("sim_id", _STR, False),
        _col(
            "column_id",
            _STR,
            False,
            'Soil column as "<cell_index>.<class_index>", or "catchment" for the basin mean',
        ),
        _col(
            "cell_index", _I32, True, "Flat (y, x) index of the SAFRAN cell; null on the basin row"
        ),
        _col(
            "class_index", _I32, True, "Soil capacity class inside the cell; null on the basin row"
        ),
        _col("x", _F64, True, "Cell center x, CRS of the run; null on the basin row"),
        _col("y", _F64, True, "Cell center y, CRS of the run; null on the basin row"),
        _col(
            "available_water_capacity",
            _F64,
            False,
            "Soil available water capacity; weighted mean on the basin row",
            unit="mm",
        ),
        _col(
            "basin_weight", _F64, False, "Weight of the column in the basin row; 1 on the basin row"
        ),
        _col("year", _I32, False, "Calendar year"),
        _col("days", _I32, False, "Days of that year inside the run; below 365 for a partial year"),
        _col("precipitation", _F64, False, "Precipitation over the days of the row", unit="mm"),
        _col("etp", _F64, False, "ETP as loaded, before kc", unit="mm"),
        _col("etr", _F64, False, "Actual evapotranspiration of the soil", unit="mm"),
        _col("residual_etp", _F64, False, "ETP the soil left unmet", unit="mm"),
        _col("recharge", _F64, False, "Recharge sent to the water table", unit="mm"),
        _col(
            "runoff",
            _F64,
            False,
            "Runoff of the sealed share, the routed curve-number share and the quick share",
            unit="mm",
        ),
        _col(
            "runoff_cn",
            _F64,
            False,
            "Curve-number share of runoff alone; 0 when curve_number is off",
            unit="mm",
        ),
        _col(
            "runoff_quick",
            _F64,
            False,
            "Soil excess beyond the infiltration ratio, run off on the day; 0 when the ratio is 1",
            unit="mm",
        ),
        _col(
            "soil_storage_change", _F64, False, "Change of the soil storage over the row", unit="mm"
        ),
        _col(
            "transit_storage_change",
            _F64,
            False,
            "Change of the transit store over the row",
            unit="mm",
        ),
        _col(
            "cn_storage_change",
            _F64,
            False,
            "Change of the curve-number routing store over the row; 0 when curve_number is off",
            unit="mm",
        ),
        _col(
            "lag_storage_change",
            _F64,
            False,
            "Change of the runoff_lag delay line over the row; 0 when runoff_lag is 0",
            unit="mm",
        ),
        _col(
            "snow_storage_change",
            _F64,
            False,
            "Change of the snow pack over the row; 0 when the snow is off",
            unit="mm",
        ),
        _col(
            "balance_residual",
            _F64,
            False,
            "P - ETR - recharge - runoff - storage changes; zero to machine precision",
            unit="mm",
        ),
        _col("unit", _STR, False, "Unit of the water depths of the row, mm"),
    ],
)
"""Annual soil-reservoir budget, one row per column and calendar year.

A ``catchment`` row per year sums the columns weighted by ``basin_weight``,
the same aggregation the printed water-budget block uses. Absent outside soil
mode.
"""


MESH_CELL_FAMILIES_SCHEMA: Final[pa.Schema] = _schema(
    "mesh_cell_families",
    pk=("sim_id", "family", "chain_id", "position"),
    columns=[
        _col("sim_id", _STR, False),
        _col("family", _STR, False, "Name of the cell family, e.g. rivers"),
        _col("chain_id", _I32, False, "Id of the chain inside its family"),
        _col("position", _I32, False, "Rank of the cell along the chain, 0 upstream"),
        _col("cell_id", _I32, False, "Cell, as its rank on the face axis of the fields"),
        _col(
            "offset_m",
            _F64,
            True,
            "Distance from the cell center to the family line, m; null when the chain gives none",
        ),
    ],
)
"""Ordered cells of every cell-intent family of the mesh (the rasterized river).

The ``mesh/face_family`` bit field says which cells belong to a family; this table
keeps the order along the line, which a bit field cannot. Absent when the mesh has
no cell chain.
"""


MESH_FACE_FAMILIES_SCHEMA: Final[pa.Schema] = _schema(
    "mesh_face_families",
    pk=("sim_id", "face_row"),
    columns=[
        _col("sim_id", _STR, False),
        _col("face_row", _I32, False, "Row of the face in the mesh family table"),
        _col("family", _STR, False, "Name of the face family, e.g. rivers"),
        _col("edge_id", _I32, False, "Rank of the face in the mesh/edge_* arrays"),
        _col("node_a", _I32, False, "First vertex of the face"),
        _col("node_b", _I32, False, "Second vertex of the face"),
        _col("cell_a", _I32, False, "Cell on the left of the oriented family line"),
        _col(
            "cell_b",
            _I32,
            False,
            "Cell on the right of the oriented family line, -1 on the boundary",
        ),
        _col("zone_left", _STR, True, "Zone on the left of the line; null when unknown"),
        _col("zone_right", _STR, True, "Zone on the right of the line; null when unknown"),
    ],
)
"""Every mesh face that lies on a face-intent family line (lakes, geology, boundaries).

A table absent from a run that stored its mesh in the cell-mesh layout means the
mesh has no such face; a run sealed before that layout has neither table nor the
``engine`` attribute on ``mesh/``.
"""


# Geographic vector files are NOT declared as a pa.Schema here: they are written
# by ``geopandas.to_parquet`` (OGC GeoParquet 1.1) and carry every column of the
# source GeoDataFrame plus the ``geo`` OGC metadata key, so no fixed pyarrow
# schema describes them faithfully. Consumers should read them with
# ``geopandas.read_parquet`` and expect at least a ``geometry`` column (WKB) plus
# the attributes the producing step attached; they are keyed logically by
# ``(sim_id, feature_name)`` via the ``geographic_features`` catalog table.
RECHARGE_ESTIMATES_SCHEMA: Final[pa.Schema] = _schema(
    "recharge_estimates",
    pk=("sim_id", "method", "station", "year", "month", "quantity"),
    columns=[
        _col("sim_id", _STR, False),
        _col(
            "method",
            _STR,
            False,
            "Estimator of [recharge_estimates], a soil law, a loaded product, run for the run's own water, input for the weather, or water_balance",
        ),
        _col("station", _STR, True, "Piezometer of a wtf row; null otherwise"),
        _col("year", _I32, True, "Calendar year; null for a value of the whole record"),
        _col("month", _I32, True, "Month, 1 to 12, of a monthly row; null for a yearly row"),
        _col(
            "quantity",
            _STR,
            False,
            "recharge, effective_rainfall, runoff, baseflow_index, recession_constant, bfi_max, infiltration_ratio, factor, precipitation, etp, rain_minus_etr or gauged_discharge",
        ),
        _col("value", _F64, False, "The number, in the unit of the row"),
        _col("unit", _STR, False, "mm for a depth over the year, - for a ratio"),
    ],
)


VIEW_SCHEMAS: Final[dict[str, pa.Schema]] = {
    "timeseries": TIMESERIES_SCHEMA,
    "budgets": BUDGETS_SCHEMA,
    "mass_balance": MASS_BALANCE_SCHEMA,
    "metrics": METRICS_SCHEMA,
    "provenance": PROVENANCE_SCHEMA,
    "observation_points": OBSERVATION_POINTS_SCHEMA,
    "data_inventory": DATA_INVENTORY_SCHEMA,
    "sfr_reaches": SFR_REACHES_SCHEMA,
    "soil_budget": SOIL_BUDGET_SCHEMA,
    "recharge_estimates": RECHARGE_ESTIMATES_SCHEMA,
    "mesh_cell_families": MESH_CELL_FAMILIES_SCHEMA,
    "mesh_face_families": MESH_FACE_FAMILIES_SCHEMA,
}
"""Map of per-simulation view name to declared :class:`pa.Schema`."""

TABLE_SCHEMAS: Final[dict[str, pa.Schema]] = {
    **VIEW_SCHEMAS,
    "parameters": PARAMETERS_SCHEMA,
    "simulation": SIMULATION_SCHEMA,
}
"""Every table a run directory can hold, by table name."""


def column_unit(table: str, column: str) -> str:
    """Return the unit of *column* of *table* from the schema metadata, ``""`` when absent."""
    metadata = TABLE_SCHEMAS[table].field(column).metadata or {}
    return metadata.get(b"unit", b"").decode("utf-8")


def schema_for(view_name: str) -> pa.Schema:
    """Return the declared :class:`pa.Schema` for ``view_name``."""
    try:
        return VIEW_SCHEMAS[view_name]
    except KeyError as exc:
        raise KeyError(f"Unknown Parquet view: {view_name!r}") from exc


def primary_key_for(view_name: str) -> tuple[str, ...]:
    """Return the declared primary key of ``view_name``, from its schema metadata."""
    metadata = schema_for(view_name).metadata or {}
    raw = metadata.get(b"hmp.pk")
    if raw is None:
        raise KeyError(f"Parquet view {view_name!r} declares no primary key")
    return tuple(raw.decode("utf-8").split(","))


def check_schema_version(metadata: dict[bytes, bytes] | None, *, document: object) -> None:
    """Refuse a table of a run whose ``hmp.schema_version`` lies outside the window.

    *metadata* is the schema metadata pyarrow returns, *document* names the file.
    """
    found = (metadata or {}).get(b"hmp.schema_version")
    writer = (metadata or {}).get(b"hydromodpy_version")
    check_version(
        None if found is None else found.decode("utf-8"),
        PARQUET_VERSIONS,
        document=str(document),
        key="hmp.schema_version",
        writer=None if writer is None else writer.decode("utf-8"),
    )


__all__ = [
    "column_unit",
    "BUDGETS_SCHEMA",
    "DATA_INVENTORY_SCHEMA",
    "PARQUET_CONVENTIONS",
    "CHECK_COLUMNS",
    "CLOCK_ROWS",
    "IDENTITY_COLUMNS",
    "MASS_BALANCE_SCHEMA",
    "MESH_CELL_FAMILIES_SCHEMA",
    "MESH_FACE_FAMILIES_SCHEMA",
    "METRICS_SCHEMA",
    "OBSERVATION_POINTS_SCHEMA",
    "PARAMETERS_SCHEMA",
    "PARQUET_SCHEMA_VERSION",
    "PARQUET_VERSIONS",
    "PROVENANCE_SCHEMA",
    "TIMESERIES_SCHEMA",
    "SFR_REACHES_SCHEMA",
    "SIMULATION_SCHEMA",
    "TABLE_SCHEMAS",
    "SOIL_BUDGET_SCHEMA",
    "VIEW_SCHEMAS",
    "check_schema_version",
    "primary_key_for",
    "schema_for",
]
