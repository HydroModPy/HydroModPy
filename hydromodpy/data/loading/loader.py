"""Runtime data loading orchestrator driven by a resolved data plan.

This module centralizes launcher data-phase loading logic so that the launcher
stays focused on orchestration order. It exposes :class:`DataLoader`,
and that is the whole surface: a second, module-level ``load_variable`` used to
sit at the bottom as "a thin pure helper for per-variable dispatch", with no
importer anywhere in the tree and its own divergent copy of the dem / geology /
hydrography branch. It was the last caller that passed ``geographic`` to a
raster variable without first filling ``mask_path`` in, and it went with that
parameter rather than being repaired.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Mapping
from datetime import datetime as dt
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ValidationError

from hydromodpy.core.console import progress
from hydromodpy.core.exceptions import (
    ConfigError,
    ConfigMissingError,
    DataError,
    HydroModPyError,
)
from hydromodpy.core.logging import get_logger
from hydromodpy.core.runtime.bounds import Bounds
from hydromodpy.core.state.scratch import preprocessing_dir
from hydromodpy.core.time.window import resolve_simulation_time_window_dates
from hydromodpy.core.workspace.path_registry import WorkspacePathRegistry
from hydromodpy.data.contracts.load_result import LoadResult
from hydromodpy.data.loading._dispatch import VARIABLE_SPECS, VariableSpec
from hydromodpy.data.loading.plan import DataLoadPlan
from hydromodpy.data.loading.store import DataStore
from hydromodpy.data.provenance.lockfile import LockedInputs

if TYPE_CHECKING:
    from hydromodpy.core.state.run_state import WorkflowContext


logger = get_logger(__name__)


class DataLoader:
    """Load data products for the resolved active variable families.

    The loader holds one :class:`DataStore` on the data folder of the run,
    built with the ``locked`` lockfile when the run is frozen,
    resolves each configured variable section, applies the simulation time
    window when relevant, and stores loaded products on the workflow context.
    """

    def __init__(
        self,
        *,
        config_path: str | Path,
        data_plan: DataLoadPlan,
        bounds: Any = None,
        locked: LockedInputs | None = None,
        cited_by: Callable[[Path], frozenset[str]] | None = None,
    ) -> None:
        self.config_path = Path(config_path).resolve()
        self.data_plan = data_plan
        self.locked = locked
        self.cited_by = cited_by
        self.bounds = bounds if bounds is not None else Bounds()
        self._store: DataStore | None = None

    def _init_store(self, workspace_paths: WorkspacePathRegistry) -> None:
        """Create the store on the data folder of the run, once."""
        if self._store is not None:
            return
        data_root = workspace_paths.data_dir
        data_root.mkdir(parents=True, exist_ok=True)
        self._store = DataStore(
            data_root=data_root,
            workspace_root=workspace_paths.root,
            bounds=self.bounds,
            locked=self.locked,
            cited=None if self.cited_by is None else partial(self.cited_by, workspace_paths.root),
        )

    def _require_store(self) -> DataStore:
        if self._store is None:
            raise ValueError("DataStore is not initialized.")
        return self._store

    def _ensure_store(self, result: WorkflowContext) -> None:
        """Initialize DataStore when internal loaders are called directly."""
        if self._store is not None:
            return
        try:
            workspace_paths = self._workspace_paths(result)
        except (AttributeError, ValueError):
            self._store = DataStore(bounds=self.bounds, locked=self.locked)
            return
        self._init_store(workspace_paths)

    @classmethod
    def known_variables(cls) -> set[str]:
        """Return every variable name the loader can dispatch."""
        return set(VARIABLE_SPECS)

    def load_all(self, result: WorkflowContext) -> None:
        """Load active data variable families into ``result``.

        Sequential types (dem, geology, hydrography) are loaded first in
        order, then the remaining independent types (observation + climatic).
        Everything runs sequentially: the store holds one in-memory index of the
        data cache, and two writers of one station would meet at its file lock.

        A variable that cannot be loaded stops the run with a typed error,
        whatever its family. Only a type the planner inferred, under
        ``data.inference_mode = "warn"``, is dropped, with a warning that
        names it.
        """
        workspace_paths = self._workspace_paths(result)
        self._init_store(workspace_paths)

        sequential = []
        independent = []
        for type_name in self.data_plan.types:
            spec = VARIABLE_SPECS.get(type_name)
            if spec is not None and spec.loader_method is not None:
                sequential.append(type_name)
            else:
                independent.append(type_name)

        with progress.task("Data families", total=len(sequential) + len(independent)) as bar:
            # Phase 1: sequential types (dependency order preserved).
            for type_name in sequential:
                self._load_single(result, type_name)
                bar.advance()

            # Phase 2: independent types, loaded one after the other (a handful
            # of variables per project, each under a second). A failure here stops the run as it
            # does for the first phase: a run that goes on without its gauge
            # or its forcing, and exits 0, is a wrong result nobody sees.
            for type_name in independent:
                self._load_single(result, type_name)
                bar.advance()

    def _load_single(self, result: WorkflowContext, type_name: str) -> None:
        """Load a single data variable."""
        spec = VARIABLE_SPECS.get(type_name)
        if spec is None:
            logger.warning("Unsupported data type '%s' in plan.", type_name)
            return
        with progress.status(f"Loading {type_name}"):
            if spec.loader_method is not None:
                getattr(self, spec.loader_method)(result)
            else:
                self._load_generic_variable(result, type_name)

    def _load_generic_variable(self, result: WorkflowContext, variable: str) -> None:
        """Generic load path for variables following the standard shape.

        Every spec in :data:`VARIABLE_SPECS` whose ``loader_method`` is
        ``None`` follows this flow:

        1. Fetch the ``[data.<variable>]`` section, bail out if absent.
        2. Apply the simulation time window (unless the spec opts out).
        3. Validate the config, resolve period/masks.
        4. Instantiate the variable and stash the result on ``loaded_data``.
        5. Run an optional post-load export hook (intermittency).
        """
        self._ensure_store(result)
        spec = VARIABLE_SPECS[variable]

        raw_section = self._get_data_section(result, variable)
        if raw_section is None:
            self._handle_missing_data_section(
                result,
                variable,
                f"missing [data.{variable}] section",
            )
            return

        if raw_section.get("formula") is not None:
            # [data.etp] formula = "oudin": the data step computes it from the
            # loaded temperature once every family is in, so nothing is fetched.
            logger.info("[data.%s] is computed by its formula after the data load", variable)
            return

        if spec.apply_simulation_window:
            self._apply_simulation_window_dates(raw_section, result)

        try:
            config_cls = getattr(
                importlib.import_module(spec.config_module),
                spec.config_class,
            )
            cfg = config_cls.model_validate(raw_section)
            period = self._resolve_period_for_spec(cfg, spec, result)
            self._apply_default_masks(cfg, result)

            export_dir = None
            if spec.export_stable_subdir:
                workspace_paths = self._workspace_paths(result)
                export_dir = (
                    preprocessing_dir(workspace_paths.project_root) / spec.export_stable_subdir
                )

            load_result = self._require_store().load_variable(
                variable,
                cfg,
                project_period=period,
                project_extent=None,
                export_dir=export_dir,
            )
            setattr(result.loaded_data, variable, load_result)
            if isinstance(load_result, LoadResult) and not load_result:
                logger.warning(nothing_loaded_message(variable, period))
        except Exception as exc:
            self._handle_data_loading_error(result, variable, exc)

    @staticmethod
    def _apply_default_masks(cfg: Any, result: WorkflowContext) -> None:
        """Fill every ``mask_path`` the model declares from the delineated watershed.

        A section declares one when the extent is a property of the request and
        not of a source -- hydrography concatenates its sources before clipping
        once. Everything else declares it per source.
        """
        geographic = result.setup.geographic
        if geographic is None:
            return
        watershed_shp = getattr(geographic, "watershed_shp", None)
        if not watershed_shp:
            return
        watershed = Path(watershed_shp)
        if "mask_path" in getattr(type(cfg), "model_fields", {}) and not getattr(
            cfg, "mask_path", None
        ):
            cfg.mask_path = watershed
        for src in getattr(cfg, "sources", ()):
            if "mask_path" not in getattr(type(src), "model_fields", {}):
                continue
            if not getattr(src, "mask_path", None):
                src.mask_path = watershed

    def _resolve_period_for_spec(
        self,
        cfg: Any,
        spec: VariableSpec,
        result: WorkflowContext,
    ) -> tuple[dt, dt] | None:
        # One precedence rule for every spec: the section window wins. It is
        # either authored, or injected from [simulation.time] by
        # _apply_simulation_window_dates for specs that opt into the injection.
        date_start = getattr(cfg, "date_start", None)
        date_end = getattr(cfg, "date_end", None)
        if date_start and date_end:
            return (dt.fromisoformat(date_start), dt.fromisoformat(date_end))
        if spec.period_source == "simulation_or_overview":
            period = self._resolve_simulation_time_window_dates(result)
            if period is not None:
                start, end = period
                return (dt.fromisoformat(start), dt.fromisoformat(end))
            overview = getattr(result.cfg, "overview", None)
            if overview is not None:
                ds = getattr(overview, "date_start", None)
                de = getattr(overview, "date_end", None)
                if ds and de:
                    return (dt.fromisoformat(ds), dt.fromisoformat(de))
        return None

    def _load_dem_data(self, result: WorkflowContext) -> None:
        """Load DEM data via DemVariable."""
        self._ensure_store(result)
        from hydromodpy.data.variables.dem.config import DemConfig

        raw_section = self._get_data_section(result, "dem")
        if raw_section is None:
            self._handle_missing_data_section(
                result,
                "dem",
                "missing [data.dem] section",
            )
            return

        try:
            dem_cfg = DemConfig.model_validate(raw_section)

            for src in dem_cfg.sources:
                if not src.mask_path and result.setup.geographic is not None:
                    src.mask_path = Path(result.setup.geographic.watershed_shp)

            result.loaded_data.dem = self._require_store().load_dem(
                dem_cfg,
                project_extent=None,
            )
        except Exception as exc:
            self._handle_data_loading_error(result, "dem", exc)

    def _load_geology_data(self, result: WorkflowContext) -> None:
        """Load geology data via GeologyVariable, then build GeologyField."""
        self._ensure_store(result)
        from hydromodpy.data.variables.geology.config import GeologyConfig
        from hydromodpy.data.variables.geology.field import build_geology_field

        raw_section = self._get_data_section(result, "geology")
        if raw_section is None:
            self._handle_missing_data_section(
                result,
                "geology",
                "missing [data.geology] section",
            )
            return

        raster_support = self._resolve_geology_raster_support(result)

        try:
            geology_cfg = GeologyConfig.model_validate(raw_section)

            geographic = result.setup.geographic
            for src in geology_cfg.sources:
                if not src.mask_path and geographic is not None:
                    src.mask_path = self._geology_request_mask(geographic)

            load_result = self._require_store().load_geology(
                geology_cfg,
                project_extent=None,
            )

            if load_result.fields:
                field_record = load_result.fields[0]
                geology_field = build_geology_field(
                    field_record,
                    geology_cfg=geology_cfg,
                    raster_support=raster_support,
                )
                result.loaded_data.geology = geology_field
            else:
                self._handle_data_loading_error(
                    result,
                    "geology",
                    ValueError("GeologyVariable returned no field records"),
                )
        except Exception as exc:
            self._handle_data_loading_error(result, "geology", exc)

    @staticmethod
    def _geology_request_mask(geographic) -> Path:
        """Return the file whose extent the geology request must cover.

        Geology feeds a heterogeneous parameter on every active cell, and the
        active domain is the buffered box by default (``domain_extent='box'``).
        The watershed polygon is smaller by the buffer, so a request clipped to
        it leaves a frame of cells that no zone covers, where K comes out 0.
        The buffered-box DEM contains every domain extent, so it is asked for.
        The watershed polygon stays the fallback when that DEM is absent.
        """
        box_dem = getattr(geographic, "watershed_box_buff_dem", None)
        if box_dem and Path(str(box_dem)).exists():
            return Path(str(box_dem))
        return Path(geographic.watershed_shp)

    @staticmethod
    def _resolve_geology_raster_support(result: WorkflowContext) -> Any:
        """Resolve raster support used by geology loading.

        Preferred source is ``setup.domain.surface_topo.support``. If no
        domain object was prepared, fallback to the geographic-derived surface.
        """
        domain = result.setup.domain
        if domain is not None and domain.surface_topo.support is not None:
            return domain.surface_topo.support

        geographic = result.setup.geographic
        if geographic is None:
            return None
        try:
            surface_topo = geographic.get_domain_surface_topo()
        except Exception:
            return None
        return surface_topo.support

    def _load_hydrography_data(self, result: WorkflowContext) -> None:
        """Load hydrography support datasets based on ``data.hydrography`` payload."""
        self._ensure_store(result)
        from hydromodpy.data.variables.hydrography.config import HydrographyConfig

        raw_section = self._get_data_section(result, "hydrography")
        if raw_section is None:
            self._handle_missing_data_section(
                result,
                "hydrography",
                "missing [data.hydrography] section",
            )
            return

        try:
            hydro_cfg = HydrographyConfig.model_validate(raw_section)
            self._apply_default_masks(hydro_cfg, result)
            workspace_paths = self._workspace_paths(result)
            geographic = result.setup.geographic
            result.loaded_data.hydrography = self._require_store().load_hydrography(
                hydro_cfg,
                out_path=workspace_paths.project_root,
                base_raster=(
                    None if geographic is None else getattr(geographic, "watershed_dem", None)
                ),
                stable_folder=preprocessing_dir(workspace_paths.project_root),
            )
        except Exception as exc:
            self._handle_data_loading_error(result, "hydrography", exc)

    def _handle_missing_data_section(
        self,
        result: WorkflowContext,
        type_name: str,
        detail: str,
    ) -> None:
        message = f"Data variable '{type_name}' is active but {detail}."
        if self._is_required_data_type(result, type_name):
            raise ConfigMissingError(message)
        logger.warning("%s The run goes on without '%s'.", message, type_name)

    def _handle_data_loading_error(
        self,
        result: WorkflowContext,
        type_name: str,
        exc: Exception,
    ) -> None:
        message = f"Failed to load data variable '{type_name}': {exc}"
        if self._is_required_data_type(result, type_name):
            raise _typed_load_failure(message, exc) from exc
        logger.warning("%s The run goes on without '%s'.", message, type_name)
        existing = getattr(result.loaded_data, type_name, None)
        if existing is not None and hasattr(existing, "warnings"):
            existing.warnings.append(message)

    def _is_required_data_type(self, result: WorkflowContext, type_name: str) -> bool:
        inferred_set = set(self.data_plan.inferred_types)
        if type_name in inferred_set and result.cfg.data.inference_mode == "warn":
            return False
        return True

    @staticmethod
    def _get_data_section(
        result: WorkflowContext,
        type_name: str,
    ) -> dict[str, Any] | None:
        section_value = getattr(result.cfg.data, type_name, None)
        if isinstance(section_value, BaseModel):
            payload = section_value.model_dump(mode="python", exclude_none=True)
            if isinstance(payload, Mapping):
                return dict(payload)
        if isinstance(section_value, Mapping):
            return dict(section_value)
        return None

    @staticmethod
    def _resolve_simulation_time_window_dates(
        result: WorkflowContext,
    ) -> tuple[str, str] | None:
        return resolve_simulation_time_window_dates(result.cfg)

    def _apply_simulation_window_dates(
        self,
        section: dict[str, Any],
        result: WorkflowContext,
    ) -> None:
        """Inject date_start/date_end from [simulation.time] when not declared.

        This is what makes [simulation.time] the single date declaration of a
        TOML file: a [data.<type>] section that declares no window inherits it,
        and one that declares a window keeps it. ``BaseVariableConfig`` rejects
        a half-declared window, so the two bounds are always both absent or
        both present here.
        """
        if section.get("date_start") or section.get("date_end"):
            return
        simulation_dates = self._resolve_simulation_time_window_dates(result)
        if simulation_dates is None:
            return
        section["date_start"], section["date_end"] = simulation_dates

    def _workspace_paths(self, result: WorkflowContext) -> WorkspacePathRegistry:
        workspace = result.setup.workspace
        if workspace is None:
            raise ValueError("Launcher setup.workspace is required before data loading.")
        if hasattr(workspace, "paths"):
            return workspace.paths
        return WorkspacePathRegistry.from_config(result.cfg.workspace)

    @staticmethod
    def _as_string_list(value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            text = value.strip()
            return [text] if text else []
        if isinstance(value, (list, tuple)):
            out: list[str] = []
            for raw in value:
                text = str(raw).strip()
                if text:
                    out.append(text)
            return out
        return []


def nothing_loaded_message(variable: str, period: Any) -> str:
    """Say that a section came back empty, so a run without its data is not silent."""
    window = ""
    if isinstance(period, tuple) and len(period) == 2 and all(period):
        window = f" and the window {period[0]:%Y-%m-%d} to {period[1]:%Y-%m-%d}"
    return (
        f"[data.{variable}] loaded nothing over this domain{window}: no station, grid "
        "or table came back. Check the station codes, the extent and the window, or "
        "remove the section."
    )


def _typed_load_failure(message: str, exc: Exception) -> Exception:
    """Return the error that stops a run whose variable could not be loaded.

    The class keeps the category of the cause, so the exit code says what went
    wrong: a missing file, a refused config, a source or cache failure. A cause
    with no category of its own becomes a :class:`DataError`.
    """
    if isinstance(exc, FileNotFoundError):
        return FileNotFoundError(message)
    if isinstance(exc, ValidationError):
        return ConfigError(message)
    if isinstance(exc, HydroModPyError):
        try:
            return type(exc)(message)
        except TypeError:
            # A class whose constructor needs more than a message.
            return ConfigError(message) if isinstance(exc, ConfigError) else DataError(message)
    return DataError(message)
