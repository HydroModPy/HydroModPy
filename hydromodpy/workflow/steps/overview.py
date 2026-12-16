"""The ``overview`` step of a prepare run: the data inventory and the panels of the catchment card.

A run with ``[workflow] mode = "prepare"`` and an ``[overview]`` section draws the
card of its catchment, what the ``overview`` mode drew before 2.0.3. The step runs
after ``prepare_solver``, which opened the run, and before ``export``, which empties
the scratch the panels read their rasters from. It writes the table
``data_inventory`` into the store, so the seal certifies it, and the panels into
``runs/<run>/figures/``. The page that shows them is written after the seal
(:func:`write_overview_page`), from the sealed run. Without ``[overview]`` the
step does nothing.

The panels read the run as it is in memory: the delineated catchment, the
derived features and the loaded data of the context. The window of the card is
``[overview] date_start`` and ``date_end``. A ``[data.<type>]`` section without a
window of its own takes the one of ``[simulation.time]``, else this one.
"""

from __future__ import annotations

from dataclasses import fields
from datetime import UTC, datetime
from pathlib import Path
from statistics import fmean
from typing import Any, ClassVar

from hydromodpy.core.console import progress
from hydromodpy.core.contracts.overview import DataOverviewState
from hydromodpy.core.exceptions import ConfigError
from hydromodpy.core.logging import get_logger
from hydromodpy.core.state.run_state import LoadedDataContext, WorkflowContext
from hydromodpy.core.time.window import data_window_dates
from hydromodpy.workflow.record.run_store import run_is_persisted, run_store
from hydromodpy.workflow.state import PipelineState

logger = get_logger(__name__)


def overview_state(ctx: WorkflowContext) -> DataOverviewState:
    """Return what the panels read of the run of *ctx*: its catchment and its loaded data.

    A prepare run builds no model, so its data step does not attach the observed
    network to the derived features. The card attaches it to its own copy, and the
    layers the run exports stay as they are.
    """
    from hydromodpy.catchment.algorithms.derived_features import (
        attach_reference_hydrographic_network,
    )

    setup = ctx.setup
    features = setup.geographic_features
    if features is not None:
        features = attach_reference_hydrographic_network(
            features, getattr(ctx.loaded_data, "hydrography", None)
        )
    return DataOverviewState(
        cfg=ctx.cfg,
        config_path=getattr(ctx, "config_path", None),
        workspace=setup.workspace,
        geographic=setup.geographic,
        geographic_features=features,
        domain_geographic=setup.domain_geographic,
        loaded_data=ctx.loaded_data,
    )


def write_overview_page(run_dir: Path) -> Path | None:
    """Write the page of a sealed run that drew the card, and return its ``index.html``."""
    from datetime import date

    from hydromodpy.display.report.engine import write_pages
    from hydromodpy.display.report.pages import overview_blocks
    from hydromodpy.results.run.view import open_run_dir
    from hydromodpy.results.storage.contract import RUN_REPORT_DIRNAME

    run = open_run_dir(run_dir)
    index = write_pages(
        run_dir / RUN_REPORT_DIRNAME,
        title=run.name or "Catchment data view",
        subtitle="Catchment data view",
        blocks=overview_blocks(run),
        rendered=date.today(),
    )
    return Path(index) if Path(index).is_file() else None


class OverviewStep:
    """Write the data inventory and draw the panels of ``[overview]``, before the seal."""

    name = "overview"
    reads: ClassVar[tuple[str, ...]] = ("ctx",)
    writes: ClassVar[tuple[str, ...]] = ("ctx", "overview_panels")
    config_sections: ClassVar[tuple[str, ...]] = ("overview",)

    def depends_on(self) -> tuple[str, ...]:
        return ("prepare_solver",)

    def rebuild_state(
        self,
        *,
        prior_state: PipelineState,
        workspace: Path,
        run_id: str,
    ) -> PipelineState:
        """Advance past a card already drawn: its table is in the store, its panels on disk."""
        ctx = prior_state.get("ctx")
        if ctx is None:
            raise ConfigError("OverviewStep.rebuild_state requires 'ctx' in state.data")
        return prior_state.advance(
            step_index=prior_state.step_index + 1,
            step_name=self.name,
            ctx=ctx,
            overview_panels=[],
        )

    def run(self, state: PipelineState) -> PipelineState:
        from hydromodpy.display.overview.report import generate_overview_report
        from hydromodpy.results.storage.contract import RUN_FIGURES_DIRNAME

        ctx = state.get("ctx")
        if ctx is None:
            raise ConfigError("OverviewStep requires 'ctx' in state.data")
        panels: list[Path] = []
        if getattr(ctx.cfg, "overview", None) is not None and run_is_persisted(ctx):
            card = overview_state(ctx)
            with progress.phase("Drawing the catchment card"):
                rows = inventory_rows(card)
                with run_store(ctx) as store:
                    store.write_view(ctx.sim_id, "data_inventory", rows)
                output_dir = Path(ctx.run_dir) / RUN_FIGURES_DIRNAME
                panels = list(generate_overview_report(card, rows, output_dir=output_dir))
            logger.debug("OverviewStep drew %d panel(s) in %s", len(panels), output_dir)
        return state.advance(
            step_index=state.step_index + 1,
            step_name=self.name,
            ctx=ctx,
            overview_panels=panels,
        )


# ----------------------------------------------------------------------
# What the card counts: the rows of data_inventory
# ----------------------------------------------------------------------


def _instant(value: Any) -> datetime | None:
    """Return a date as a UTC instant, or None."""
    if value is None:
        return None
    import pandas as pd

    stamp = pd.Timestamp(value)
    moment: datetime = stamp.to_pydatetime()
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


# ----------------------------------------------------------------------
# What the overview counts: the rows of data_inventory and inputs.json
# ----------------------------------------------------------------------

_POINT_FAMILIES = ("hydrometry", "piezometry", "intermittency", "water_quality")
"""Families whose points are stations: one ``station`` row per station."""

_PER_DAY_UNITS = frozenset({"mm/day", "mm d-1", "mm/d"})


def inventory_rows(state: DataOverviewState) -> list[dict[str, Any]]:
    """Return the rows of ``data_inventory`` for the loaded data of *state*.

    One ``family`` row per family requested or loaded (``records`` is 0 for a
    family that was requested and not loaded, and its period is the window it
    asked for), one ``station`` row per station
    of a point family and one ``well`` row per well of ``[flow.sinks_sources]``.
    A station seen in several records (water quality emits one per parameter)
    is one row whose period is the union of its records.
    """
    data_cfg = getattr(state.cfg, "data", None)
    requested = {str(item).strip().lower() for item in getattr(data_cfg, "types", ()) or ()}
    inherited = data_window_dates(state.cfg)
    rows: list[dict[str, Any]] = []
    for family in _family_order(data_cfg):
        loaded = getattr(state.loaded_data, family, None)
        if family not in requested and not loaded:
            continue
        section = getattr(data_cfg, family, None)
        first, last = _records_window(loaded)
        if first is None and last is None and section is not None:
            first, last = _section_window(section, inherited)
        mean_value, unit = _family_mean(family, loaded)
        rows.append(
            _row(
                "family",
                family,
                source=", ".join(_source_names(section)),
                first=first,
                last=last,
                records=_object_count(loaded),
                mean_value=mean_value,
                unit=unit,
            )
        )
        if family in _POINT_FAMILIES:
            rows.extend(_station_rows(family, loaded))
    rows.extend(_well_rows(state))
    return rows


def _row(row_kind: str, family: str, **values: Any) -> dict[str, Any]:
    """Return a full row: every column of the schema except ``sim_id``."""
    row: dict[str, Any] = {
        "row_kind": row_kind,
        "family": family,
        "source": "",
        "item_id": "",
        "name": None,
        "x": None,
        "y": None,
        "crs_epsg": None,
        "first": None,
        "last": None,
        "records": 0,
        "mean_value": None,
        "unit": None,
    }
    row.update(values)
    return row


def _family_order(data_cfg: Any) -> tuple[str, ...]:
    """Return the families in the order of ``[data].types``, then the others."""
    ordered: list[str] = []
    for family in getattr(data_cfg, "types", ()) or ():
        name = str(family).strip().lower()
        if name and name not in ordered:
            ordered.append(name)
    # loaded_plan_types is the record of the last load, not a family.
    ordered.extend(
        f.name
        for f in fields(LoadedDataContext)
        if f.name not in ordered and f.name != "loaded_plan_types"
    )
    return tuple(ordered)


def _source_names(section: Any) -> list[str]:
    names = (getattr(source, "source", "") for source in getattr(section, "sources", ()) or ())
    return [str(name) for name in names if name]


def _section_window(
    section: Any, inherited: tuple[str, str] | None
) -> tuple[datetime | None, datetime | None]:
    """Return the window a section asked for: its own, else the one it inherits.

    A section without a window field, such as the DEM, asks for none.
    """
    if not hasattr(section, "date_start"):
        return None, None
    start = section.date_start or None
    end = getattr(section, "date_end", None) or None
    if start is None and end is None and inherited is not None:
        start, end = inherited
    return _instant(start), _instant(end)


def _records_window(load_result: Any) -> tuple[datetime | None, datetime | None]:
    """Return the union of the periods the records of a load result cover."""
    starts, ends = [], []
    for record in getattr(load_result, "all_records", ()) or ():
        start, end = _record_span(record)
        if start is not None:
            starts.append(start)
        if end is not None:
            ends.append(end)
    return (min(starts) if starts else None, max(ends) if ends else None)


def _record_span(record: Any) -> tuple[datetime | None, datetime | None]:
    """Return the first and last instant a record holds a value at.

    The ``date_start`` and ``date_end`` of a point record are the window it
    was asked for, so a station measured from 2021 in a 2019 request would
    read 2019. The dated values say where the measure starts and stops. A
    record without dated values, a field for instance, keeps its own window.
    """
    import pandas as pd

    data = getattr(record, "data", None)
    if isinstance(data, pd.DataFrame) and {"datetime", "value"} <= set(data.columns):
        stamps = pd.to_datetime(data.loc[data["value"].notna(), "datetime"], errors="coerce")
        stamps = stamps.dropna()
        if stamps.empty:
            return None, None
        return _instant(stamps.min()), _instant(stamps.max())
    return (
        _instant(getattr(record, "date_start", None)),
        _instant(getattr(record, "date_end", None)),
    )


def _object_count(load_result: Any) -> int:
    """Count the points and the fields a family loaded."""
    if not load_result:
        return 0
    count = len(getattr(load_result, "points", ()) or ()) + len(
        getattr(load_result, "fields", ()) or ()
    )
    return count or 1


def _family_mean(family: str, load_result: Any) -> tuple[float | None, str | None]:
    """Return the mean of the recharge in mm/year, else the mean in its own unit."""
    if family != "recharge" or not load_result:
        return None, None
    values: list[float] = []
    units: list[str] = []
    for record in getattr(load_result, "points", ()) or ():
        data = getattr(record, "data", None)
        if data is None or "value" not in data:
            continue
        series = data["value"].dropna()
        if not series.empty:
            values.append(float(series.mean()))
            units.append(str(getattr(record, "unit", "") or ""))
    for record in getattr(load_result, "fields", ()) or ():
        mean_value = _field_mean(record)
        if mean_value is not None:
            values.append(mean_value)
            units.append(str(getattr(record, "unit", "") or ""))
    if not values:
        return None, None
    unit = units[0]
    mean_value = fmean(values)
    if unit.lower() in _PER_DAY_UNITS:
        return mean_value * 365.25, "mm/year"
    return mean_value, unit or None


def _field_mean(record: Any) -> float | None:
    """Return the mean of a field over space and time, or None when it cannot be read."""
    import numpy as np

    try:
        dataset = record.dataset
        if hasattr(dataset, "data_vars"):
            arrays = [np.asarray(dataset[name].values, dtype=float) for name in dataset.data_vars]
        else:
            arrays = [np.asarray(dataset, dtype=float)]
    except Exception:
        # A field that cannot be opened has no mean; the row keeps its count.
        return None
    means = [float(np.nanmean(array)) for array in arrays if array.size]
    finite = [value for value in means if np.isfinite(value)]
    return fmean(finite) if finite else None


def _station_rows(family: str, load_result: Any) -> list[dict[str, Any]]:
    """Return one row per station of a point family, deduplicated by station id."""
    stations: dict[str, dict[str, Any]] = {}
    for record in getattr(load_result, "points", ()) or ():
        station = str(getattr(record, "station_id", ""))
        location = getattr(record, "location", None)
        start, end = _record_span(record)
        row = stations.get(station)
        if row is None:
            metadata = getattr(location, "metadata", None)
            name = metadata.get("station_name") or metadata.get("name") if metadata else None
            stations[station] = _row(
                "station",
                family,
                source=str(getattr(record, "source", "") or ""),
                item_id=station,
                name=None if not name else str(name),
                x=_float_or_none(getattr(location, "x", None)),
                y=_float_or_none(getattr(location, "y", None)),
                crs_epsg=_epsg(getattr(location, "crs", None)),
                first=start,
                last=end,
                records=1,
            )
            continue
        row["records"] += 1
        if start is not None and (row["first"] is None or start < row["first"]):
            row["first"] = start
        if end is not None and (row["last"] is None or end > row["last"]):
            row["last"] = end
    return list(stations.values())


def _well_rows(state: DataOverviewState) -> list[dict[str, Any]]:
    """Return the ``pumping`` family row and one row per well of the configuration."""
    sinks = getattr(getattr(state.cfg, "flow", None), "sinks_sources", None)
    wells = getattr(sinks, "wells", None) or {}
    if not wells:
        return []
    rows: list[dict[str, Any]] = []
    total = 0.0
    units = "m3/s"
    for well_id, well in wells.items():
        flux = _mean_flux(getattr(well, "flux", None))
        units = str(getattr(well, "units", units) or units)
        if flux is not None and flux < 0:
            total += -flux
        location = getattr(well, "location", None)
        rows.append(
            _row(
                "well",
                "pumping",
                item_id=str(well_id),
                x=_float_or_none(getattr(location, "x", None)),
                y=_float_or_none(getattr(location, "y", None)),
                records=1,
                mean_value=flux,
                unit=units,
            )
        )
    family = _row("family", "pumping", records=len(rows), mean_value=total, unit=units)
    return [family, *rows]


def _mean_flux(flux: Any) -> float | None:
    if isinstance(flux, bool) or flux is None:
        return None
    if isinstance(flux, (int, float)):
        return float(flux)
    if isinstance(flux, (list, tuple)) and flux:
        return fmean(float(item) for item in flux)
    return None


def _float_or_none(value: Any) -> float | None:
    return None if value is None else float(value)


def _epsg(crs: Any) -> int | None:
    """Return the EPSG code of a CRS given as a code, a string or an object, else None."""
    if crs in (None, ""):
        return None
    from pyproj import CRS
    from pyproj.exceptions import CRSError

    try:
        return CRS.from_user_input(crs).to_epsg()
    except CRSError:
        return None


__all__ = ("OverviewStep", "inventory_rows", "overview_state", "write_overview_page")
