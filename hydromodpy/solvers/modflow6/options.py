"""The options of the MODFLOW 6 flow: the [solver] table with name = "modflow6".

One table per part of the solver, each named after what it does, then `Options` that holds them:

    AdaptiveSteps   [solver.time_steps]      the adaptive time step (ATS)
    StartSolve      [solver.start]           the runs that find a start
    FullGradient    [solver.full_gradient]   when XT3D is on
    SurfaceWater    [solver.surface_water]   the lakes (LAK) and the rivers (SFR)
    MatrixSolver    [solver.matrix_solver]   the numbers of IMS a preset gives
    FlowTerms       [solver.flow_terms]      the flow, the storage and the drains

The word in capitals at the end of a description is the name of the key in the manual of MODFLOW 6.
`packages.py` writes them in the input files.
"""

from __future__ import annotations

from typing import Literal

from pydantic import model_validator

from hydromodpy.options import Numbers, dev, expert, needs, user
from hydromodpy.options import Options as OptionsBase
from hydromodpy.solvers.transport import Duration
from hydromodpy.units import Length


# %% steps and starts
class AdaptiveSteps(Numbers):
    """How the adaptive time step changes. The table needs `ats` = true."""

    cut: float = expert(
        5.0,
        gt=1,
        unit="-",
        description="Factor that divides a time step that did not converge, before it is tried again. "
        "A larger one gets through a hard period in fewer tries, with shorter steps.",
    )
    growth: float = expert(
        1.0,
        ge=1,
        unit="-",
        description="Factor that lengthens the next step after an easy one, never over the declared "
        "step. At 1 the steps stay short until the end of the period once one was cut.",
    )
    first: Duration | None = expert(
        None,
        gt=0,
        unset="the declared step",
        examples=["1 h"],
        description="First step of each period. A short one gets through a sudden change, and "
        "`growth` lengthens the next ones.",
    )
    longest: Duration | None = expert(
        None,
        gt=0,
        unset="the declared step",
        examples=["10 days"],
        description="Longest step the solver may take.",
    )
    outer_fraction: float | None = expert(
        None,
        ge=0,
        le=0.5,
        unit="-",
        unset="the value of MODFLOW",
        examples=[0.25],
        description="Share of `outer_maximum` under which a step was easy and the next one grows. "
        "A step that takes more than the rest of it is followed by a shorter one.",
    )
    river_courant: float | None = expert(
        None,
        gt=0,
        unit="cell",
        unset="no limit",
        examples=[1.0],
        description="Most reaches the river water may cross in one step (SFR ATS_COURANT). It is "
        "read with rivers that store water.",
    )


class StartSolve(Numbers):
    """The closure of the runs that only give the state a run starts from.

    Such a run starts far from its answer, and the run that follows closes at its own tolerance.
    """

    closure: Length = expert(
        1.0e-3,
        gt=0,
        description="Head closure of these runs. The larger of it and of the closures of the "
        "solver is taken, so a tighter value than `outer_dvclose` changes nothing.",
    )
    iterations: int = expert(
        1000,
        ge=1,
        description="Outer and inner iterations these runs may take, when it is more than the "
        "solver has.",
    )


# %% gradient and surface water
class FullGradient(Numbers):
    """When the full gradient (XT3D) is switched on while `xt3d` is unset, and how it is solved.

    It is always on for a tilted K tensor and on triangles.
    """

    skew_angle: float = expert(
        30.0,
        gt=0,
        lt=90,
        unit="degree",
        description="Angle between the line of two cell centres and the normal of their face above "
        "which the face is skewed. The flow through a skewed face is wrong without the full gradient.",
    )
    skew_share: float = expert(
        0.05,
        ge=0,
        lt=1,
        unit="-",
        description="Share of skewed faces the mesh may hold before the full gradient is on. "
        "A larger one keeps the faster scheme on a worse mesh.",
    )
    anisotropy_tolerance: float = dev(
        1.0e-6,
        ge=0,
        lt=1,
        unit="-",
        description="Relative difference of K and K22 under which a cell counts as isotropic.",
    )
    axis_tolerance: float = dev(
        1.0e-6,
        ge=0,
        lt=45,
        unit="degree",
        description="Angle under which an axis of K counts as along the rows or the columns of the "
        "grid, where the faster scheme is exact.",
    )
    right_hand_side: bool = expert(
        False,
        description="Put the terms of the far cells on the right hand side (XT3D RHS). The matrix is "
        "smaller, and the solve takes more iterations.",
    )


class SurfaceWater(Numbers):
    """How the lakes (LAK) and the rivers (SFR) are solved."""

    surface_depression: Length = expert(
        0.1,
        ge=0,
        description="Depth of the hollows of a lake bed, over which the exchange with the aquifer "
        "goes smoothly to zero when the lake dries. It serves when no lake sets its own "
        "`surface_depression`. A larger one helps a drying lake to converge.",
    )
    river_sweeps: int | None = expert(
        None,
        ge=1,
        unset="1 when the reaches are numbered downstream and take no drain water, else the 100 "
        "of MODFLOW 6",
        examples=[100],
        description="Times the flow is routed through the reaches in one outer iteration "
        "(MAXIMUM_PICARD_ITERATIONS).",
    )
    river_iterations: int | None = expert(
        None,
        ge=1,
        unset="the value of MODFLOW",
        examples=[200],
        description="Iterations that find the depth of one reach (SFR MAXIMUM_ITERATIONS).",
    )
    river_depth_change: Length | None = expert(
        None,
        gt=0,
        unset="the value of MODFLOW",
        examples=["0.01 mm"],
        description="Change of the depth of a reach under which its iterations stop (SFR "
        "MAXIMUM_DEPTH_CHANGE).",
    )
    lake_iterations: int | None = expert(
        None,
        ge=1,
        unset="the value of MODFLOW",
        examples=[200],
        description="Iterations that find the stages of the lakes (LAK MAXIMUM_ITERATIONS).",
    )
    lake_stage_change: Length | None = expert(
        None,
        gt=0,
        unset="the value of MODFLOW",
        examples=["0.01 mm"],
        description="Change of the stage of a lake under which its iterations stop (LAK "
        "MAXIMUM_STAGE_CHANGE).",
    )


# %% the linear solver and the flow terms
NEWTON_DAMPING = {
    "backtracking_number": 0,
    "under_relaxation_theta": 0.7,
    "under_relaxation_kappa": 0.1,
}
"""What HydroModPy writes in IMS over the preset COMPLEX, with Newton, for the keys left unset.

A water table that reaches the drains opens many of them in one outer iteration, so the full Newton
step makes the residual larger before the next one makes it small. The backtracking of COMPLEX (20
tries, a residual that may grow by 5 %) then keeps 1 % of each step, and the step ends at
`outer_maximum`. Without it, theta and kappa stop the oscillation of the cells that open and close.
On the Nancon (6794 cells, 132 months), 26 couples of K and Sy that failed converge, and the others
take 5 to 9 times fewer outer iterations for heads within 0.03 mm."""

NEWTON_DAMPING_UNSET = "{} with Newton and the preset complex, else the value of the preset"


class MatrixSolver(Numbers):
    """The numbers of the solver (IMS) that the preset `complexity` gives while they are unset."""

    relaxation_gamma: float | None = expert(
        None,
        ge=0,
        unit="-",
        unset="the value of the preset",
        examples=[0.2],
        description="Weight of the past head changes in the under-relaxation "
        "(UNDER_RELAXATION_GAMMA). With the simple method it is the share of a change that is kept.",
    )
    relaxation_theta: float | None = expert(
        None,
        gt=0,
        le=1,
        unit="-",
        unset=NEWTON_DAMPING_UNSET.format(NEWTON_DAMPING["under_relaxation_theta"]),
        examples=[0.5],
        description="Factor that cuts the weight of a head change that changes sign "
        "(UNDER_RELAXATION_THETA). A smaller one calms an oscillation and takes more iterations.",
    )
    relaxation_kappa: float | None = expert(
        None,
        ge=0,
        unit="-",
        unset=NEWTON_DAMPING_UNSET.format(NEWTON_DAMPING["under_relaxation_kappa"]),
        examples=[0.05],
        description="Amount added to that weight when the head change keeps its sign "
        "(UNDER_RELAXATION_KAPPA).",
    )
    relaxation_momentum: float | None = expert(
        None,
        ge=0,
        le=1,
        unit="-",
        unset="the value of the preset",
        examples=[0.001],
        description="Share of the past changes added to the head change (UNDER_RELAXATION_MOMENTUM).",
    )
    backtracking_tolerance: float | None = expert(
        None,
        ge=1,
        unit="-",
        unset="the value of the preset",
        examples=[1.1],
        description="Growth of the residual that is accepted before a head change is shortened "
        "(BACKTRACKING_TOLERANCE).",
    )
    backtracking_reduction: float | None = expert(
        None,
        gt=0,
        lt=1,
        unit="-",
        unset="the value of the preset",
        examples=[0.2],
        description="Factor that shortens it (BACKTRACKING_REDUCTION_FACTOR).",
    )
    backtracking_residual: float | None = expert(
        None,
        ge=0,
        unit="m3/s",
        unset="the value of the preset",
        examples=[0.002],
        description="Residual under which no head change is shortened (BACKTRACKING_RESIDUAL_LIMIT).",
    )
    closure_rule: Literal["strict", "l2norm_rclose", "relative_rclose"] | None = expert(
        None,
        unset="the largest flow of a cell",
        examples=["relative_rclose"],
        description="How `inner_rclose` is read: met at the first inner iteration, as the norm over "
        "all the cells, or as a share of the first residual.",
    )
    relaxation_factor: float | None = expert(
        None,
        ge=0,
        le=1,
        unit="-",
        unset="the value of the preset",
        examples=[0.97],
        description="Relaxation of the preconditioner (RELAXATION_FACTOR). Near 1 it saves "
        "iterations and may fail to converge.",
    )
    orthogonalizations: int | None = expert(
        None,
        ge=0,
        unset="the value of the preset",
        examples=[2],
        description="Iterations between two restarts of the method bicgstab "
        "(NUMBER_ORTHOGONALIZATIONS).",
    )
    scaling_method: Literal["diagonal", "l2norm"] | None = expert(
        None,
        unset="no scaling",
        examples=["l2norm"],
        description="Scale the matrix before it is solved, for K over many orders of magnitude.",
    )
    no_pseudo_transient: Literal["first", "all"] | None = expert(
        None,
        unset="steady periods get it",
        examples=["all"],
        description="Take the pseudo-transient terms away from the first steady period or from all of "
        "them (NO_PTC). They help a steady Newton solve that is far from its answer.",
    )


class FlowTerms(Numbers):
    """How the flow between cells (NPF), the storage (STO) and the drains (DRN) are computed."""

    cell_averaging: Literal["logarithmic", "amt-lmk", "amt-hmk"] | None = expert(
        None,
        unset="the harmonic mean",
        examples=["logarithmic"],
        description="Mean of the K of two neighbour cells (ALTERNATIVE_CELL_AVERAGING). The harmonic "
        "one is for a sharp contact, the logarithmic one for a K that changes slowly. Not with the full "
        "gradient, see `xt3d`.",
    )
    vertical_conductance: Literal["variable", "dewatered"] | None = expert(
        None,
        unset="constant in time",
        examples=["variable"],
        description="Let the vertical conductance follow the saturated thickness of the upper cell, "
        "and of the lower one too when it is dewatered (VARIABLECV). It needs newton = false.",
    )
    perched: bool = expert(
        False,
        description="Limit the flow down to a cell whose head is under its top, as below a perched "
        "aquifer (PERCHED). It needs newton = false.",
    )
    highest_saturation: bool = expert(
        False,
        description="Take the saturated thickness of a face from the cell with the higher bottom when "
        "the bottoms of two cells differ (HIGHEST_CELL_SATURATION). It needs newton = true.",
    )
    confined_storage: bool = expert(
        False,
        description="Count the storage of Ss in the confined cells only (SS_CONFINED_ONLY). Else it is "
        "added to Sy in proportion to the saturation.",
    )
    fixed_cell: bool = expert(
        False,
        description="Lose the recharge and the evaporation of a dry cell, in place of moving them to the "
        "cell under it (FIXED_CELL). It needs newton = false.",
    )
    drain_depth: Length | None = expert(
        None,
        gt=0,
        unset="a drain is open or closed",
        examples=["10 cm"],
        description="Head above a drain over which its conductance grows smoothly from zero "
        "(AUXDEPTHNAME). It helps a seepage front to converge, and drains less at low heads.",
    )


# %% the [solver] section
class Options(OptionsBase):
    """[solver] with name = "modflow6": the MODFLOW 6 flow solver.

    The words are the ones of the MODFLOW 6 input files, lower case: the IMS package reads
    `outer_dvclose`, `inner_maximum`, `linear_acceleration`, ..., the GWF one `newton`, the
    NPF one `xt3d`, `rewet`, the ATS utility `ats`, the OC one saves every step or the last
    one. `time_limit` bounds one solve; the clock of the call bounds the whole run. The tables
    under it hold the numbers of one part each.
    """

    choices = ({"well_reduction": (), "well_reduction_length": ()},)
    ties = (needs("time_steps", ("ats", True)), needs("well_reduction_length", ("newton", True)))

    name: Literal["modflow6"] = "modflow6"
    runner: Literal["api", "subprocess"] = expert(
        "api",
        description='Run libmf6 in a process of its own ("api"), or the mf6 program, which writes '
        "a budget file and is slower.",
    )
    every_step: bool = user(False, description="Save every time step, not one value per period.")
    profile: bool = expert(
        False, description="Write how long each part of MODFLOW 6 takes in the listing."
    )
    save_specific_discharge: bool = user(
        True, description="Compute the specific discharge of each cell, so the run can keep it."
    )
    save_saturation: bool = user(
        True, description="Compute the saturated fraction of each cell, so the run can keep it."
    )
    complexity: Literal["simple", "moderate", "complex"] = expert(
        "complex",
        description="Preset of the linear solver (IMS), which gives every setting left unset here. "
        '"simple" is the fastest and fails first on a cell that dries.',
    )
    outer_dvclose: float = expert(
        1e-4,
        gt=0,
        unit="m",
        description="Largest head change of the last outer iteration of a step. A smaller one closes "
        "the water balance better and costs iterations.",
    )
    inner_dvclose: float = expert(
        1e-4,
        gt=0,
        unit="m",
        description="Largest head change of the last inner iteration. Keep it at most equal to "
        "`outer_dvclose`.",
    )
    outer_maximum: int = expert(
        500, gt=0, description="Outer iterations of a time step before it counts as failed."
    )
    inner_maximum: int = expert(
        500, gt=0, description="Inner iterations of the linear solver in one outer iteration."
    )
    inner_rclose: float | None = expert(
        None,
        gt=0,
        unit="m3/s",
        unset="the value of the preset",
        examples=[1e-6],
        description="Largest flow left without balance in a cell by the linear solver.",
    )
    backtracking_number: int | None = expert(
        None,
        ge=0,
        unset=NEWTON_DAMPING_UNSET.format(NEWTON_DAMPING["backtracking_number"]),
        examples=[10],
        description="Times an outer iteration that made the residual larger may be shortened. Where "
        "many drains open at once it can block the solve, see `matrix_solver` for the damping.",
    )
    linear_acceleration: Literal["cg", "bicgstab"] | None = expert(
        None,
        unset="the one of the preset",
        examples=["bicgstab"],
        description="Method of the linear solver. The conjugate gradient (cg) is for a symmetric "
        "matrix, so neither with Newton nor with XT3D.",
    )
    preconditioner_levels: int | None = expert(
        None,
        gt=0,
        unset="the value of the preset",
        examples=[5],
        description="Fill levels of the preconditioner. More of them take memory and save iterations.",
    )
    preconditioner_drop_tolerance: float | None = expert(
        None,
        ge=0,
        unit="-",
        unset="the value of the preset",
        examples=[1e-4],
        description="Size under which the preconditioner drops a term. A smaller one keeps more terms.",
    )
    reordering_method: Literal["none", "rcm", "md"] = expert(
        "none",
        description="Order the matrix is solved in: as the cells come, reverse Cuthill McKee, or "
        "minimum degree.",
    )
    under_relaxation: Literal["none", "simple", "cooley", "dbd"] | None = expert(
        None,
        unset="the one of the preset",
        examples=["dbd"],
        description="Method that shortens the head change of an outer iteration when it oscillates.",
    )
    newton: bool = expert(
        True,
        description="Solve with Newton-Raphson and upstream weighting, so a cell can dry and rewet.",
    )
    newton_under_relaxation: bool = expert(
        True, description="Bring back the head of a cell that Newton sends under its bottom."
    )
    rewet: bool | None = expert(
        None,
        unset="no rewetting",
        examples=[True],
        description="Let a dry cell rewet without Newton. It needs newton = false.",
    )
    rewet_wetfct: float = expert(
        0.1,
        gt=0,
        unit="-",
        description="Share of the head above the bottom given to a cell that rewets (WETFCT).",
    )
    rewet_iwetit: int = expert(
        1, gt=0, description="Outer iterations between two tries to rewet the cells (IWETIT)."
    )
    rewet_ihdwet: int = expert(
        0,
        description="Head of a cell that rewets (IHDWET): 0 takes it from the wet neighbour, another "
        "value from `rewet_wetdry`.",
    )
    rewet_wetdry: float = expert(
        0.1,
        gt=0,
        unit="m",
        description="Height of the head of a neighbour above the bottom of a dry cell that rewets it "
        "(WETDRY).",
    )
    xt3d: bool | None = expert(
        None,
        unset="on where the mesh or the K tensor needs it, see `full_gradient`",
        examples=[True],
        description="Compute the full head gradient at each face (NPF XT3D). It is exact on any mesh "
        "and slower.",
    )
    full_gradient: FullGradient = expert(
        FullGradient(), description="When the full gradient is on by itself."
    )
    equal_thickness: Length = dev(
        1.0e-3,
        ge=0,
        description="Difference of thickness under which two cells of the first layer are as thick. "
        "The top of a thinner cell is raised to the thickest one, see `computational_top`.",
    )
    well_reduction: float = expert(
        0.1,
        gt=0,
        le=1,
        unit="-",
        description="Share of the thickness of a cell under which MODFLOW 6 reduces what a well "
        "pumps, down to nothing in a dry cell. A larger one helps to converge and pumps less. "
        "It is read with Newton.",
    )
    pumped_share: float = dev(
        0.9,
        ge=0,
        le=1,
        unit="-",
        description="A warning names the wells that get less than this share of what they ask for.",
    )
    well_reduction_length: Length | None = expert(
        None,
        gt=0,
        unset="a share, see `well_reduction`",
        examples=["50 cm"],
        description="The same threshold as a height of water above the bottom of the cell "
        "(FLOW_REDUCTION_LENGTH).",
    )
    matrix_solver: MatrixSolver = expert(
        MatrixSolver(), description="Numbers of the solver (IMS) that the preset gives when unset."
    )
    flow_terms: FlowTerms = expert(
        FlowTerms(), description="How the flow, the storage and the drains are computed."
    )
    ats: bool = expert(
        False, description="Adaptive time step (ATS): a step that fails is cut and tried again."
    )
    ats_dtmin: float = expert(
        60.0, gt=0, unit="s", description="Shortest adaptive step. The run fails under it."
    )
    time_steps: AdaptiveSteps = expert(
        AdaptiveSteps(), description="How the adaptive step is cut and grows."
    )
    start: StartSolve = expert(
        StartSolve(), description="Closure of the runs that find a steady or a cyclic start."
    )
    surface_water: SurfaceWater = expert(
        SurfaceWater(), description="How the lakes and the rivers are solved."
    )
    forcing_mode: Literal["auto", "inline", "ts6"] = expert(
        "auto",
        description="How the forcings of the lakes and the rivers are written: rows in each period, "
        "TS6 files, or the one that suits the number of periods.",
    )
    ts6_min_periods: int = expert(
        120, gt=0, description='Periods above which forcing_mode = "auto" writes TS6 files.'
    )
    lak_implicit: bool = expert(
        False,
        description="Solve the lake stages in the matrix of the heads (LAK IMPLICIT), not by turns.",
    )
    time_limit: Duration | None = expert(
        None,
        gt=0,
        unset="the seconds of the call",
        examples=["2 h"],
        description="Longest time one solve may take; never above the seconds of the call.",
    )

    @model_validator(mode="after")
    def _the_relaxation_is_read(self) -> Options:
        """Every relaxation number of matrix_solver needs an under_relaxation, and theta, kappa and
        momentum need the dbd one, which the presets moderate and complex take."""
        numbers = self.matrix_solver
        method = self.under_relaxation or ("none" if self.complexity == "simple" else "dbd")
        dbd = (numbers.relaxation_theta, numbers.relaxation_kappa, numbers.relaxation_momentum)
        if method == "none" and numbers.relaxation_gamma is not None:
            raise ValueError("matrix_solver.relaxation_gamma needs an under_relaxation")
        if method != "dbd" and any(value is not None for value in dbd):
            raise ValueError(
                "relaxation_theta, relaxation_kappa and relaxation_momentum need "
                'under_relaxation = "dbd"'
            )
        return self

    @model_validator(mode="after")
    def _the_backtracking_is_read(self) -> Options:
        """The backtracking numbers of matrix_solver need backtracking_number above zero, or the preset
        complex without Newton."""
        numbers, tries = self.matrix_solver, self.backtracking_number
        written = (
            numbers.backtracking_tolerance,
            numbers.backtracking_reduction,
            numbers.backtracking_residual,
        )
        on = self.complexity == "complex" and not self.newton if tries is None else tries > 0
        if not on and any(value is not None for value in written):
            raise ValueError("the backtracking numbers of matrix_solver need backtracking_number")
        return self

    @model_validator(mode="after")
    def _the_linear_solve_is_read(self) -> Options:
        """In matrix_solver, closure_rule needs inner_rclose and orthogonalizations needs the method
        bicgstab."""
        numbers, method = self.matrix_solver, self.linear_acceleration
        if numbers.closure_rule is not None and self.inner_rclose is None:
            raise ValueError("matrix_solver.closure_rule needs inner_rclose")
        cg = method == "cg" or (method is None and self.complexity == "simple" and not self.newton)
        if cg and numbers.orthogonalizations is not None:
            raise ValueError(
                'matrix_solver.orthogonalizations needs linear_acceleration = "bicgstab"'
            )
        return self

    @model_validator(mode="after")
    def _the_terms_go_with_newton(self) -> Options:
        """In flow_terms, vertical_conductance, perched and fixed_cell need newton = false, and
        highest_saturation needs newton = true, as matrix_solver.no_pseudo_transient does."""
        terms = self.flow_terms
        without = {
            "vertical_conductance": terms.vertical_conductance is not None,
            "perched": terms.perched,
            "fixed_cell": terms.fixed_cell,
        }
        if self.newton and (named := [key for key, on in without.items() if on]):
            raise ValueError(f"flow_terms.{named[0]} needs newton = false")
        if not self.newton and terms.highest_saturation:
            raise ValueError("flow_terms.highest_saturation needs newton = true")
        if not self.newton and self.matrix_solver.no_pseudo_transient is not None:
            raise ValueError("matrix_solver.no_pseudo_transient needs newton = true")
        return self

    @model_validator(mode="after")
    def _the_full_gradient_stands_alone(self) -> Options:
        """The full gradient replaces cell_averaging, vertical_conductance and perched of flow_terms, so
        xt3d = true refuses them, and right_hand_side is refused with xt3d = false."""
        if self.xt3d is True and (named := terms_against_xt3d(self)):
            raise ValueError(f"flow_terms.{named[0]} needs xt3d = false")
        if self.xt3d is False and self.full_gradient.right_hand_side:
            raise ValueError("full_gradient.right_hand_side needs xt3d")
        return self


def terms_against_xt3d(options: Options) -> list[str]:
    """The written keys of `flow_terms` that NPF refuses with XT3D.

    Parameters
    ----------
    options : Options
        Options of the solver, from `[solver]`.

    Returns
    -------
    list[str]
        Names of the keys of `flow_terms` that are written and NPF refuses with XT3D.
    """
    terms = options.flow_terms
    written = {
        "cell_averaging": terms.cell_averaging is not None,
        "vertical_conductance": terms.vertical_conductance is not None,
        "perched": terms.perched,
    }
    return [key for key, on in written.items() if on]
