"""Pydantic and runtime configuration for MODFLOW-NWT expert parameters."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Annotated

from pydantic import Field, PositiveFloat, model_validator

from hydromodpy.core.config_kit.base import HydroModelBase
from hydromodpy.core.config_kit.field_metadata import field_metadata
from hydromodpy.core.config_kit.profile import Profile
from hydromodpy.core.units.types import LengthMeters
from hydromodpy.solver.modflow_grid.sgrid_config import SolverSGridConfig


class NwtSolverConfig(HydroModelBase):
    """MODFLOW-NWT solver package settings."""

    version: Annotated[str, Profile.EXPERT] = Field(
        default="mfnwt",
        description="MODFLOW executable/version identifier passed to FloPy.",
    )
    listunit: Annotated[int, Profile.EXPERT] = Field(
        default=2,
        description="Fortran unit number used for the MODFLOW list file.",
        json_schema_extra=field_metadata(unit="-"),
    )
    verbose: Annotated[bool, Profile.EXPERT] = Field(
        default=False,
        description="Enable verbose FloPy logging for model setup.",
    )
    headtol: Annotated[float, Profile.EXPERT] = Field(
        default=1e-4,
        description="Head closure criterion for the NWT nonlinear solver.",
    )
    fluxtol: Annotated[float, Profile.EXPERT] = Field(
        default=500.0 / 86400.0,
        description=(
            "Flux closure criterion of the NWT nonlinear solver, in m3/s: HydroModPy "
            "writes MODFLOW-NWT in seconds. The default is the 500 m3/day of the NWT "
            "manual. A value of 500 here would be 500 m3/s, a bound no model reaches."
        ),
        json_schema_extra=field_metadata(unit="m3/s"),
    )
    maxiterout: Annotated[int, Profile.EXPERT] = Field(
        default=5000,
        description="Maximum outer nonlinear iterations in the NWT solver.",
        json_schema_extra=field_metadata(unit="-"),
    )
    thickfact: Annotated[float, Profile.EXPERT] = Field(
        default=1e-5,
        ge=0,
        lt=0.5,
        description=(
            "Fraction of the cell thickness over which MODFLOW-NWT smooths the saturated "
            "thickness, and so the conductance and the storage, to zero near the bottom and "
            "the top of a cell (THICKFACT of the NWT package). Dimensionless."
        ),
        json_schema_extra=field_metadata(unit="-"),
    )
    linmeth: Annotated[int, Profile.EXPERT] = Field(
        default=2,
        description=(
            "Linear solver of MODFLOW-NWT: 1 for GMRES, 2 for chi-MD. chi-MD is the "
            "default: on a stiff recession GMRES stops reducing the residual and NWT "
            "then accepts a frozen head as converged, with a budget off by 200 per cent."
        ),
        json_schema_extra=field_metadata(unit="-"),
    )
    iprnwt: Annotated[int, Profile.EXPERT] = Field(
        default=1,
        description="NWT print flag controlling iteration diagnostics in listing outputs.",
        json_schema_extra=field_metadata(unit="-"),
    )
    ibotav: Annotated[int, Profile.EXPERT] = Field(
        default=1,
        description="NWT option for averaging saturated thickness at the cell bottom.",
        json_schema_extra=field_metadata(unit="-"),
    )
    options: Annotated[str, Profile.EXPERT] = Field(
        default="MODERATE",
        description=(
            "Preset of the NWT nonlinear solver and of its linear solver: SIMPLE, MODERATE "
            "or COMPLEX. MODERATE is the default: under chi-MD, COMPLEX runs BiCGSTAB on a "
            "level-15 incomplete factorization, which diverged at the first solve of a "
            "ten-layer catchment model."
        ),
    )
    continue_run: Annotated[bool, Profile.EXPERT] = Field(
        default=False,
        description="If true, continue NWT iterations on partially converged stress periods.",
    )
    backflag: Annotated[int, Profile.EXPERT] = Field(
        default=0,
        description="NWT backtracking activation flag.",
        json_schema_extra=field_metadata(unit="-"),
    )
    stoptol: Annotated[float, Profile.EXPERT] = Field(
        default=1e-10,
        description="NWT backtracking stopping tolerance.",
    )


class DisConfig(HydroModelBase):
    """DIS package settings."""

    itmuni: Annotated[int, Profile.DEV] = Field(
        default=0,
        description=(
            "DIS time unit code (ITMUNI). Recorded, not obeyed: the launcher writes "
            "seconds because [simulation.time] already materializes every period length "
            "in seconds, so the run is in seconds whatever this says."
        ),
        json_schema_extra=field_metadata(unit="-"),
    )


class BasConfig(HydroModelBase):
    """BAS package settings."""

    hnoflo: Annotated[float, Profile.EXPERT] = Field(
        default=-9999.0,
        description="BAS no-flow head sentinel value (HNOFLO).",
    )


class UpwConfig(HydroModelBase):
    """UPW package settings."""

    iphdry: Annotated[int, Profile.EXPERT] = Field(
        default=1,
        description="UPW dry-cell head output flag (IPHDRY).",
        json_schema_extra=field_metadata(unit="-"),
    )
    hdry: Annotated[float, Profile.EXPERT] = Field(
        default=-100.0,
        description="UPW dry-cell head value (HDRY).",
    )
    layvka: Annotated[int, Profile.EXPERT] = Field(
        default=1,
        description="UPW flag controlling VKA interpretation per layer (LAYVKA).",
        json_schema_extra=field_metadata(unit="-"),
    )


class EvtConfig(HydroModelBase):
    """EVT package settings."""

    nevtop: Annotated[int, Profile.EXPERT] = Field(
        default=3,
        description="EVT option code that defines how ET extinction depth is applied (NEVTOP).",
        json_schema_extra=field_metadata(unit="-"),
    )
    ievt: Annotated[int, Profile.EXPERT] = Field(
        default=1,
        description="EVT integer array selector used when NEVTOP requires layer indices (IEVT).",
        json_schema_extra=field_metadata(unit="-"),
    )
    ipakcb: Annotated[int, Profile.EXPERT] = Field(
        default=1,
        description="EVT cell-by-cell budget output flag (IPAKCB).",
        json_schema_extra=field_metadata(unit="-"),
    )


class OcConfig(HydroModelBase):
    """OC package settings."""

    compact: Annotated[bool, Profile.EXPERT] = Field(
        default=True,
        description="Enable compact budget format in OC outputs.",
    )


class WelConfig(HydroModelBase):
    """WEL package settings."""

    ipakcb: Annotated[int, Profile.EXPERT] = Field(
        default=1,
        description="WEL cell-by-cell budget output flag (IPAKCB).",
        json_schema_extra=field_metadata(unit="-"),
    )


class LmtConfig(HydroModelBase):
    """LMT package settings."""

    output_file_name: Annotated[str, Profile.EXPERT] = Field(
        default="mt3d_link.ftl",
        description="LMT output filename used to couple MODFLOW to MT3DMS.",
    )
    extension: Annotated[str, Profile.EXPERT] = Field(
        default="lmt8",
        description="LMT package filename extension.",
    )
    output_format: Annotated[str, Profile.EXPERT] = Field(
        default="unformatted",
        description="LMT file format (typically 'formatted' or 'unformatted').",
    )


class ModflowRuntimeConfig(HydroModelBase):
    """Expert runtime settings grouped by MODFLOW-NWT package."""

    nwt: Annotated[NwtSolverConfig, Profile.EXPERT] = Field(
        default_factory=NwtSolverConfig,
        description="NWT solver and executable settings.",
    )
    dis: Annotated[DisConfig, Profile.EXPERT] = Field(
        default_factory=DisConfig,
        description="DIS package settings.",
    )
    bas: Annotated[BasConfig, Profile.EXPERT] = Field(
        default_factory=BasConfig,
        description="BAS package settings.",
    )
    upw: Annotated[UpwConfig, Profile.EXPERT] = Field(
        default_factory=UpwConfig,
        description="UPW package settings.",
    )
    evt: Annotated[EvtConfig, Profile.EXPERT] = Field(
        default_factory=EvtConfig,
        description="EVT package settings.",
    )
    oc: Annotated[OcConfig, Profile.EXPERT] = Field(
        default_factory=OcConfig,
        description="OC package settings.",
    )
    wel: Annotated[WelConfig, Profile.EXPERT] = Field(
        default_factory=WelConfig,
        description="WEL package settings.",
    )
    lmt: Annotated[LmtConfig, Profile.EXPERT] = Field(
        default_factory=LmtConfig,
        description="LMT package settings.",
    )


class ModflowProcessSpecificConfig(HydroModelBase):
    """Process-specific parameters used by selected MODFLOW packages."""

    vka: Annotated[float, Profile.EXPERT] = Field(
        default=1.0,
        description="Vertical hydraulic conductivity control passed to the UPW package (VKA).",
        json_schema_extra=field_metadata(unit="-"),
    )
    exdp: Annotated[LengthMeters, Profile.EXPERT] = Field(
        default=1.0,
        gt=0.0,
        description=(
            "Extinction depth (metres) used by the EVT package (EXDP). "
            "Accepts inline units, e.g. '1 m', '50 cm'."
        ),
    )


class ModflowConfig(HydroModelBase):
    """Expert-level MODFLOW configuration organized by concern."""

    runtime: Annotated[ModflowRuntimeConfig, Profile.EXPERT] = Field(
        default_factory=ModflowRuntimeConfig,
        description="MODFLOW runtime package options grouped by package.",
    )
    process_specific: Annotated[ModflowProcessSpecificConfig, Profile.EXPERT] = Field(
        default_factory=ModflowProcessSpecificConfig,
        description="Process-specific package controls (currently UPW/EVT knobs).",
    )
    sgrid: Annotated[SolverSGridConfig, Profile.USER] = Field(
        default_factory=SolverSGridConfig,
        description=(
            "How the top of the solver grid is sampled from the DEM; the planar grid is "
            "[mesh] and the layering is [domain.layers]."
        ),
    )
    wall_clock_limit_s: Annotated[PositiveFloat | None, Profile.EXPERT] = Field(
        default=None,
        description=(
            "Wall-clock budget (seconds) of one trial of a parallel calibration under this "
            "backend. Its worker is killed past it, so one stuck trial cannot wedge the "
            "session. None keeps the built-in default (14400 s)."
        ),
    )
    solve_time_limit_s: Annotated[PositiveFloat | None, Profile.EXPERT] = Field(
        default=None,
        description=(
            "Wall-clock budget (seconds) of each MODFLOW-NWT process this backend starts: "
            "the solve of a run or of a calibration trial, and the auxiliary steady solve. "
            "Past it the process is killed and the solve fails with HMPY.E402. None sets no "
            "limit. It caps one process, not a trial, whose model build and scoring take "
            "two to three times the solve; the workers of a parallel calibration keep their "
            "own cap, wall_clock_limit_s."
        ),
    )

    @model_validator(mode="after")
    def _check_the_zonal_top_reads_no_channel_tree(self) -> ModflowConfig:
        """Refuse a zonal top that asks for a channel tree this backend never reads."""
        top_sampling = self.sgrid.top_sampling
        if (
            top_sampling is not None
            and top_sampling.mode == "zonal"
            and top_sampling.channel_source != "none"
        ):
            raise ValueError(
                "[solver.modflow_nwt.sgrid.top_sampling] mode = 'zonal' with "
                f"channel_source = {top_sampling.channel_source!r}: MODFLOW-NWT does "
                "not read the channel tree for the zonal top, so the channel cells would "
                "get the hillslope statistic like the others. Set channel_source = 'none' "
                "(median only) or run MODFLOW 6."
            )
        return self


def _coerce_modflow_config(
    config: ModflowConfig | Mapping[str, object] | None = None,
) -> ModflowConfig:
    if config is None:
        return ModflowConfig()
    if isinstance(config, ModflowConfig):
        return config
    if isinstance(config, Mapping):
        return ModflowConfig.model_validate(dict(config))
    raise TypeError("modflow_config must be None, ModflowConfig, or a mapping of values")


@dataclass(frozen=True)
class ModflowSpecifParams:
    """Runtime container grouped by configuration section.

    Uses the validated Pydantic models directly instead of duplicating fields
    into separate frozen dataclasses.
    """

    runtime: ModflowRuntimeConfig = field(default_factory=ModflowRuntimeConfig)
    process_specific: ModflowProcessSpecificConfig = field(
        default_factory=ModflowProcessSpecificConfig,
    )
    sgrid: SolverSGridConfig = field(default_factory=SolverSGridConfig)

    @classmethod
    def from_config(
        cls,
        config: ModflowConfig | Mapping[str, object] | None = None,
    ) -> ModflowSpecifParams:
        """Build runtime params from validated Pydantic config or raw mapping."""
        validated = _coerce_modflow_config(config)
        return cls(
            runtime=validated.runtime,
            process_specific=validated.process_specific,
            sgrid=validated.sgrid,
        )
