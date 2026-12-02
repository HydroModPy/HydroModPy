"""Pydantic and runtime configuration for MODFLOW 6 expert parameters."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import Field, model_validator

from hydromodpy.core.config_kit.base import HydroModelBase
from hydromodpy.core.config_kit.calibrable import Calibrable
from hydromodpy.core.config_kit.field_metadata import field_metadata
from hydromodpy.core.config_kit.profile import Profile
from hydromodpy.core.config_kit.types import PositiveFloat, PositiveInt
from hydromodpy.solver.modflow_grid.sgrid_config import SolverSGridConfig


class Modflow6RuntimeConfig(HydroModelBase):
    """Expert runtime settings used to build and solve MODFLOW 6 packages."""

    mf6_executable_name: Annotated[str, Profile.EXPERT] = Field(
        default="mf6",
        description="MODFLOW 6 executable name or absolute path.",
    )
    ims_print_option: Annotated[Literal["NONE", "SUMMARY", "ALL"], Profile.EXPERT] = Field(
        default="NONE",
        description=(
            "IMS PRINT_OPTION. 'SUMMARY' adds one line per time step to the "
            "listing with the outer and inner iteration counts, which is the "
            "only way to tell an expensive iteration from too many of them. "
            "Deliberately NOT tied to mf_verbose: that switch also sets "
            "print_input and print_flows on the whole model, and on a run with "
            "one drain per cell those print every boundary flux at every step. "
            "'NONE' by default; 'SUMMARY' costs a line per step."
        ),
    )
    print_head: Annotated[bool, Profile.EXPERT] = Field(
        default=False,
        description=(
            "Re-print the whole head field, formatted as text, into the model "
            "listing at every output step. Nothing in the package reads it, and "
            "the binary head file already carries the same numbers. It costs "
            "DISK, not time: on a 25 m mesh of about 240 000 cells, 1826 daily steps "
            "wrote a listing of about 3 GB, but a one-variable-at-a-time probe put "
            "its effect on the solve at -0.4 per cent, inside the noise. Default "
            "false to stop producing the file, not to go faster. "
            "The listing keeps its budget summaries and its convergence reports "
            "either way, and Mf6ListBudget reads those."
        ),
    )
    save_specific_discharge: Annotated[bool, Profile.EXPERT] = Field(
        default=True,
        description=(
            "Compute and write the cell-by-cell Darcy velocity (DATA-SPDIS). "
            "Required by particle tracking and by any velocity figure. The cost "
            "is the COMPUTATION, not the write: MODFLOW interpolates a velocity "
            "vector per cell at every step. Measured by changing this switch alone "
            "on a 25 m mesh of about 240 000 cells, it is about a fifth of the "
            "solve. A calibration that only scores a discharge series "
            "should turn it off."
        ),
    )
    save_saturation: Annotated[bool, Profile.EXPERT] = Field(
        default=True,
        description=(
            "Compute and write the cell saturation (DATA-SAT). Measured by changing "
            "this switch alone on a 25 m mesh of about 240 000 cells, it is about a "
            "tenth of the solve. Same reasoning as save_specific_discharge: the cost "
            "is the per-cell computation, and the two together are worth about a "
            "third."
        ),
    )
    mf6_runner: Annotated[Literal["subprocess", "api"], Profile.EXPERT] = Field(
        default="subprocess",
        description=(
            "MODFLOW 6 solve dispatch: 'subprocess' runs the mf6 executable, 'api' "
            "drives libmf6 via the optional modflowapi package. Both write the same "
            "simulation, so output extraction is identical."
        ),
    )
    mf6_api_timeout_s: Annotated[PositiveFloat | None, Profile.EXPERT] = Field(
        default=None,
        description=(
            "Wall-clock budget (seconds) of one trial of a parallel calibration, whichever "
            "runner solves it; its worker is killed past it so one stuck trial cannot wedge "
            "the session. None keeps the built-in default (14400 s)."
        ),
    )
    solve_time_limit_s: Annotated[PositiveFloat | None, Profile.EXPERT] = Field(
        default=None,
        description=(
            "Wall-clock budget (seconds) of each MODFLOW 6 process this backend starts: the "
            "solve of a run or of a calibration trial, and each auxiliary steady or spin-up "
            "solve. Past it the process is killed and the solve fails with HMPY.E402. None "
            "sets no limit. It caps one process, not a trial, whose model build and scoring "
            "take two to three times the solve; the workers of a parallel calibration keep "
            "their own cap, mf6_api_timeout_s. The subprocess runner only: libmf6 runs "
            "inside the HydroModPy process and cannot be killed, so mf6_runner = 'api' "
            "refuses it."
        ),
    )
    mf6_ims_complexity: Annotated[Literal["SIMPLE", "MODERATE", "COMPLEX"], Profile.EXPERT] = Field(
        default="COMPLEX",
        description="IMS complexity preset for MODFLOW 6: SIMPLE, MODERATE, or COMPLEX.",
    )
    mf_verbose: Annotated[bool, Profile.EXPERT] = Field(
        default=False,
        description="Enable verbose FloPy logging for MODFLOW 6 setup and execution.",
    )
    mf6_outer_dvclose: Annotated[PositiveFloat, Profile.EXPERT] = Field(
        default=1e-4,
        description="IMS outer-iteration head-change convergence criterion.",
    )
    mf6_inner_dvclose: Annotated[PositiveFloat, Profile.EXPERT] = Field(
        default=1e-4,
        description="IMS inner-iteration head-change convergence criterion.",
    )
    mf6_outer_maximum: Annotated[PositiveInt, Profile.EXPERT] = Field(
        default=500,
        description="Maximum number of IMS outer iterations.",
        json_schema_extra=field_metadata(unit="-"),
    )
    mf6_inner_maximum: Annotated[PositiveInt, Profile.EXPERT] = Field(
        default=500,
        description="Maximum number of IMS inner iterations.",
        json_schema_extra=field_metadata(unit="-"),
    )
    mf6_inner_rclose: Annotated[PositiveFloat | None, Profile.EXPERT] = Field(
        default=None,
        description=(
            "IMS inner-iteration flow-residual closure (L^3/T in run units). "
            "None keeps the complexity-preset default."
        ),
    )
    mf6_backtracking_number: Annotated[int | None, Profile.EXPERT] = Field(
        default=None,
        ge=0,
        description=(
            "IMS residual-reduction backtracking: maximum number of backtracking "
            "steps tried per outer iteration (BACKTRACKING_NUMBER). Zero turns "
            "backtracking off. None keeps the complexity-preset default (20 for "
            "COMPLEX). Backtracking can stall the outer loop when a boundary "
            "package feeds flow back to another (DRN to MVR to SFR); setting 0 "
            "then often converges faster."
        ),
        json_schema_extra=field_metadata(unit="-"),
    )
    mf6_linear_acceleration: Annotated[Literal["CG", "BICGSTAB"] | None, Profile.EXPERT] = Field(
        default=None,
        description=(
            "IMS linear acceleration: CG for symmetric matrices, BICGSTAB for the "
            "non-symmetric Newton formulation. None keeps the preset default."
        ),
    )
    mf6_preconditioner_levels: Annotated[PositiveInt | None, Profile.EXPERT] = Field(
        default=None,
        description=(
            "IMS ILUT fill: entries kept per row of each incomplete factor. A fill "
            "as wide as the matrix band, with a zero drop tolerance, gives a "
            "complete factorization. None keeps the preset default (5 for COMPLEX)."
        ),
        json_schema_extra=field_metadata(unit="-"),
    )
    mf6_preconditioner_drop_tolerance: Annotated[float | None, Profile.EXPERT] = Field(
        default=None,
        ge=0.0,
        description=(
            "IMS ILUT drop tolerance: factor entries below it are dropped. Zero "
            "keeps every entry the fill allows. None keeps the preset default "
            "(1e-4 for COMPLEX)."
        ),
    )
    mf6_reordering_method: Annotated[Literal["none", "rcm", "md"], Profile.EXPERT] = Field(
        default="none",
        description=(
            "IMS REORDERING_METHOD: order of the matrix rows before the incomplete "
            "factorization. 'rcm' is reverse Cuthill-McKee, which narrows the band; "
            "'md' is minimum degree, which limits the fill. 'none' keeps the cell "
            "numbering of the mesh and writes nothing to the IMS file. The ordering "
            "changes the preconditioner, so the iteration count and the time, not the "
            "converged heads beyond the closure criteria. Measured on Voronoi DISV "
            "meshes of 14 400 to 144 000 cells, with a shuffled or a row-sorted "
            "numbering, and on a steady Flume solve of 73 400 cells, 'rcm' and 'md' "
            "never cut the inner iterations (3 to 73 per cent more), and the time "
            "did not drop beyond the noise of a loaded machine."
        ),
    )
    mf6_under_relaxation: Annotated[
        Literal["NONE", "SIMPLE", "COOLEY", "DBD"] | None, Profile.EXPERT
    ] = Field(
        default=None,
        description=(
            "IMS non-linear under-relaxation scheme. DBD is recommended with Newton. "
            "None keeps the preset default."
        ),
    )
    mf6_enable_rewet: Annotated[bool | None, Profile.EXPERT] = Field(
        default=None,
        description=(
            "Enable NPF cell rewetting. When left to None, HydroModPy "
            "keeps rewetting disabled unless explicitly enabled."
        ),
    )
    mf6_newton: Annotated[bool, Profile.EXPERT] = Field(
        default=True,
        description=(
            "Enable the MODFLOW 6 Newton-Raphson formulation. Catchment cells are "
            "always convertible (unconfined), so Newton with under-relaxation is the "
            "robust default. Unlike MODFLOW-NWT, it builds the horizontal conductance "
            "from the full cell thickness times the upstream saturation. The grid "
            "MODFLOW 6 reads therefore has a computational top that gives every cell "
            "of the top layer the same thickness, so that this conductance is the one "
            "of NWT; the ground stays in every package and in the run store."
        ),
    )
    mf6_newton_under_relaxation: Annotated[bool, Profile.EXPERT] = Field(
        default=True,
        description=("Enable MODFLOW 6 Newton under-relaxation when mf6_newton is true."),
    )
    mf6_ats: Annotated[bool, Profile.EXPERT] = Field(
        default=False,
        description=(
            "Enable MODFLOW 6 adaptive time stepping (ATS) on transient periods. Each "
            "period starts at the step simulation.time.substeps_per_period asked for and "
            "MF6 subdivides below it only where the solver cannot converge (e.g. littoral "
            "wet/dry under Newton); it never grows past that step, so turning ATS on "
            "cannot coarsen a run. When on, OC saves per period end so the extraction "
            "still sees one record per period. Default off (baseline)."
        ),
    )
    mf6_ats_dtmin_s: Annotated[PositiveFloat, Profile.EXPERT] = Field(
        default=60.0,
        description="Minimum ATS time step in seconds (only used when mf6_ats is true).",
    )
    mf6_enable_xt3d: Annotated[bool | None, Profile.EXPERT] = Field(
        default=None,
        description=(
            "Enable MF6 NPF XT3D terms. When left to None, XT3D turns on where a "
            "consistent result needs it, with a RuntimeWarning: a tilted K tensor (a "
            "non-zero flow parameter angle2 or angle3, which MF6 reads only under XT3D), "
            "and a K22 different from K on a cell whose angle1 is not a multiple of 90 "
            "degrees, or anywhere on an unstructured mesh. Without XT3D the two-point flux "
            "drops the cross terms of such a tensor, and the head error does not shrink "
            "with refinement. XT3D also turns on, with an INFO log, on triangle cells and "
            "on a significantly non-orthogonal mesh. A structured grid with K along its "
            "axes, or an orthogonal mesh with K22 equal to K, keeps it off. XT3D "
            "costs from about 1.5 times the MF6 run time on one layer to about 10 times "
            "on ten layers. true turns it on without a warning; false turns it off, "
            "with a RuntimeWarning when a consistent result needs it."
        ),
    )
    mf6_rewet_wetfct: Annotated[PositiveFloat, Profile.EXPERT] = Field(
        default=0.1,
        description="MF6 NPF rewet WETFCT factor.",
        json_schema_extra=field_metadata(unit="-"),
    )
    mf6_rewet_iwetit: Annotated[PositiveInt, Profile.EXPERT] = Field(
        default=1,
        description="MF6 NPF rewet IWETIT interval.",
        json_schema_extra=field_metadata(unit="-"),
    )
    mf6_rewet_ihdwet: Annotated[int, Profile.EXPERT] = Field(
        default=0,
        description="MF6 NPF rewet IHDWET flag.",
        json_schema_extra=field_metadata(unit="-"),
    )
    mf6_rewet_wetdry: Annotated[PositiveFloat, Profile.EXPERT] = Field(
        default=0.1,
        description="MF6 NPF WETDRY threshold used when rewetting is active.",
    )

    @model_validator(mode="after")
    def _refuse_a_time_limit_the_api_runner_cannot_hold(self) -> Modflow6RuntimeConfig:
        """Refuse a solve time limit with the in-process runner, which cannot be killed."""
        if self.solve_time_limit_s is not None and self.mf6_runner == "api":
            raise ValueError(
                "solve_time_limit_s needs mf6_runner = 'subprocess': with 'api', libmf6 runs "
                "inside the HydroModPy process and a stuck solve cannot be killed. Drop one "
                "of the two keys."
            )
        return self


class Modflow6ProcessSpecificConfig(HydroModelBase):
    """Process-specific parameters used by selected MODFLOW 6 packages."""

    vka: Annotated[PositiveFloat, Profile.EXPERT] = Field(
        default=1.0,
        description=(
            "Uniform vertical anisotropy ratio kh/kv (dimensionless, > 0); k33 = k / vka. "
            "Default 1.0 is vertically isotropic. For spatial control declare a per-cell 'Kv' "
            "flow parameter instead, which is mutually exclusive with a non-unit vka and is a "
            "direct conductivity, never a mode-switched value. Vertical anisotropy is "
            "grid-aligned and needs no XT3D. The rest of the tensor is set by the flow "
            "parameters 'K22', 'angle1', 'angle2' and 'angle3'; a tilt, or a K22 off the "
            "grid axes, turns XT3D on."
        ),
        json_schema_extra=field_metadata(
            calibrable=Calibrable(
                search_space="log",
                sampling="log_uniform",
                units="-",
                excluded_by=("flow.param.Kv",),
            ),
            unit="-",
        ),
    )
    evt_extinction_depth: Annotated[PositiveFloat, Profile.EXPERT] = Field(
        default=1.0,
        description=(
            "Meters; extinction depth for the EVT sink used when recharge negatives "
            "are routed to EVT. The routed deficit tapers linearly from the cell top "
            "to this depth and stops below it, so a sustained climatic deficit can "
            "saturate near this value."
        ),
        json_schema_extra=field_metadata(unit="m"),
    )
    lak_forcing_mode: Annotated[Literal["auto", "inline", "ts6"], Profile.EXPERT] = Field(
        default="auto",
        description=(
            "How time-varying LAK forcings are written. 'inline' expands values "
            "into the LAK PERIOD block, emitting one row per stress period whenever "
            "the value changes. 'ts6' always routes non-constant forcings to "
            "external MF6 TS6 files. 'auto' keeps constant/short forcings inline "
            "and routes only genuinely long series (nper > ts6_min_periods) to TS6."
        ),
    )
    ts6_min_periods: Annotated[PositiveInt, Profile.EXPERT] = Field(
        default=120,
        description=(
            "Period count above which 'auto' mode offloads a non-constant LAK "
            "forcing to a TS6 file."
        ),
        json_schema_extra=field_metadata(unit="-"),
    )


class Modflow6Config(HydroModelBase):
    """Expert-level MODFLOW 6 configuration organized by concern."""

    runtime: Annotated[Modflow6RuntimeConfig, Profile.EXPERT] = Field(
        default_factory=Modflow6RuntimeConfig,
        description="MODFLOW 6 runtime options.",
    )
    process_specific: Annotated[Modflow6ProcessSpecificConfig, Profile.EXPERT] = Field(
        default_factory=Modflow6ProcessSpecificConfig,
        description="Process-specific controls for MODFLOW 6 flow packages.",
    )
    sgrid: Annotated[SolverSGridConfig, Profile.USER] = Field(
        default_factory=SolverSGridConfig,
        description=(
            "How the top of the solver grid is sampled from the DEM; the planar grid is "
            "[mesh] and the layering is [domain.layers]."
        ),
    )

    @property
    def runner(self) -> str:
        """How MODFLOW 6 is started, read by the dispatcher before any solve is built.

        ``'subprocess'`` runs the mf6 executable, ``'api'`` drives libmf6 through
        the optional modflowapi package. Read here so the generic pre-solve step
        names no backend: a backend that states no ``runner`` is started as a
        subprocess.
        """
        return self.runtime.mf6_runner

    @property
    def wall_clock_limit_s(self) -> float | None:
        """Wall-clock budget of one trial of a parallel calibration, in seconds.

        ``None`` keeps the built-in default of the calibration workers. A test
        worker reading the options of the backend that runs takes this, so one
        stuck trial cannot wedge a whole search, whichever backend it runs.
        """
        return self.runtime.mf6_api_timeout_s


def _coerce_modflow6_config(
    config: Modflow6Config | Mapping[str, object] | None = None,
) -> Modflow6Config:
    if config is None:
        return Modflow6Config()
    if isinstance(config, Modflow6Config):
        return config
    if isinstance(config, Mapping):
        return Modflow6Config.model_validate(dict(config))
    raise TypeError("modflow6_config must be None, Modflow6Config, or a mapping of values")


@dataclass(frozen=True)
class Modflow6SpecifParams:
    """Runtime container grouped by MODFLOW 6 configuration section.

    Uses the validated Pydantic models directly instead of duplicating fields
    into separate frozen dataclasses.
    """

    runtime: Modflow6RuntimeConfig = field(default_factory=Modflow6RuntimeConfig)
    process_specific: Modflow6ProcessSpecificConfig = field(
        default_factory=Modflow6ProcessSpecificConfig,
    )
    sgrid: SolverSGridConfig = field(default_factory=SolverSGridConfig)

    @classmethod
    def from_config(
        cls,
        config: Modflow6Config | Mapping[str, object] | None = None,
    ) -> Modflow6SpecifParams:
        validated = _coerce_modflow6_config(config)
        return cls(
            runtime=validated.runtime,
            process_specific=validated.process_specific,
            sgrid=validated.sgrid,
        )
