"""Transport of a solute by MT3D-USGS behind a MODFLOW-NWT flow.

MT3D-USGS (Bedekar et al. 2016, USGS TM 6-A53), the successor of MT3DMS (Zheng and Wang 1999,
report SERDP-99-1), solves the advection-dispersion-reaction equation of one dissolved solute
on the DIS grid of the flow,

    d(n sat C)/dt = div(n sat D grad C) - div(q C) + q_s C_s - decay,

with n the effective porosity (-), C the concentration (kg/m3), D the dispersion tensor
(m2/s), q the specific discharge of the flow (m/s), q_s the recharge (m/s) at the
concentration C_s and decay the reaction term. The flow q is not recomputed: `build`
brings the unformatted link file of the LMT package of the solved NWT run
(`mt3d_link.ftl`) into the work folder of the transport and points the MT3D name file
at it.

Units are SI end to end: the flow runs in seconds, so PERLEN is in s, the UCN times are
in s and the mass budget is in kg. One concentration is saved per stress period, at its
end (NPRS = NPER and TIMPRS = the cumulative period ends). A cell that is inactive, or
that NWT dried, reads CINACT in the UCN: with the DRYCELL option the solver keeps the
solute mass of a dried cell inside the model and gives it back when the cell rewets, so
the mass never vanishes, and the store reads NaN there. `read` also writes the solute
mass balance, one row per period in kg/s, from the listing of the run.

Only the recharge brings the solute. The water of a constant head or of a well that injects
enters at zero concentration, which is what MT3D-USGS takes without a word on them. The water
that evaporates leaves its solute in the cell, as in GWT.

A zero-order decay does not empty a cell: about `decay_rate` times one step of the flow stays
where the exact answer is zero, 1.3e-3 kg/m3 for 2e-9 kg/m3/s and steps of 7.5 days. Raise `nstp`
to lower it in proportion, or use GWT, which goes down to the closure of its solver.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import model_validator

from hydromodpy.budget import percent_error
from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.model import Model
from hydromodpy.options import Numbers, expert, needs
from hydromodpy.platform import bin_dir, binary_name
from hydromodpy.solvers import Sim, bring, execute, time_limit, transport, work_folder
from hydromodpy.solvers.modflow_nwt import flow as nwt
from hydromodpy.solvers.transport import Duration, SoluteOptions, decay_per_s
from hydromodpy.time import lengths

# %% constants
KIND = "transport"
REQUIRES = (("flow", "modflow_nwt"),)
SUPPORTS = frozenset()
MESHES = frozenset({"regular"})
COLUMN = None
MUTABLE = frozenset()
WRITES = ("concentration", "mass_balance")
BINARIES = ("mt3dusgs",)

TRANSPORT = "mt3dms"
"""The name of this transport in `TRANSPORTS` and in [transport]."""

COLUMN_WIDTH = 10
"""Characters of one number in the fixed format of the BTN file (F10.0)."""

NOISE_SHARE = 1.0e-9
"""Share of the largest solute mass the aquifer can hold under which a balance term is
round-off, so a box that exchanges nothing has no percent error."""

CONCENTRATION_FILE = "MT3D001.UCN"
"""The file of the concentrations of the first solute, MT3D-USGS chooses its name."""

INACTIVE_CONCENTRATION = 1.0e30
"""CINACT: the concentration MT3D-USGS writes in an inactive or dried cell of the UCN."""

MXSTRN_EXCEEDED = "EXCEEDS SPECIFIED MAXIMUM (MXSTRN)"
"""The sentence the MT3D-USGS listing prints when a period stopped at MXSTRN."""

BUDGET_TITLE = "CUMULATIVE MASS BUDGETS"
STORAGE_ROWS = ("MASS STOR (FLOW MODEL)", "MASS STORAGE (SOLUTE)")
_BUDGET_PERIOD = re.compile(r"STRESS PERIOD\s+(\d+)")
_BUDGET_ROW = re.compile(
    r"^\s+(\S.*?):\s+(\S+)(?:\s+KG)?\s+(-?[\d.]\S*)(?:\s+KG)?\s*$", re.MULTILINE
)
"""The title, the period and one row (name, in, out) of the mass budget of the listing."""

SOLUTE_UNIT = "kg s-1"
"""The unit of the solute rows of the mass_balance table, rates like the water rows."""


# %% options
class TransportSteps(Numbers):
    """The steps of the transport, which cut each time step of the flow."""

    courant: float = expert(
        0.75,
        gt=0,
        le=1,
        unit="cell",
        description="Most cells the solute may cross in one transport step (PERCEL), so the "
        "Courant number. A smaller one is more exact and takes more steps.",
    )
    most: int = expert(
        50_000,
        ge=1,
        description="Transport steps one stress period may take (MXSTRN). A run that needs more is "
        "refused, since MT3D-USGS leaves the period before its end.",
    )
    first: Duration | None = expert(
        None,
        gt=0,
        unset="the longest one the Courant number allows",
        examples=["1 h"],
        description="First transport step of each flow step (DT0).",
    )
    growth: float = expert(
        1.0,
        ge=1,
        unit="-",
        description="Factor between two transport steps (TTSMULT). It is read with the schemes upstream "
        "and central.",
    )
    longest: Duration | None = expert(
        None,
        gt=0,
        unset="no limit",
        examples=["5 days"],
        description="Longest transport step (TTSMAX). It is read with the schemes upstream and central.",
    )


class LinearSolve(Numbers):
    """When the linear solver of the concentration stops (GCG)."""

    closure: float = expert(
        1.0e-5,
        gt=0,
        lt=1,
        unit="-",
        description="Relative change of the concentration under which the solve stops (CCLOSE). "
        "The manual advises 1e-4 to 1e-6.",
    )
    outer_iterations: int = expert(
        10,
        ge=1,
        description="Outer iterations (MXITER). The matrix changes between two of them for a law "
        "that is not linear only, so a few are enough.",
    )
    inner_iterations: int = expert(
        50, ge=1, description="Inner iterations in one outer iteration (ITER1)."
    )
    preconditioner: Literal["jacobi", "ssor", "cholesky"] = expert(
        "cholesky",
        description="Preconditioner (ISOLVE). The incomplete Cholesky one converges the fastest and "
        "takes the most memory.",
    )
    relaxation: float = expert(
        1.0,
        gt=0,
        lt=2,
        unit="-",
        description="Relaxation factor of the ssor preconditioner (ACCL).",
    )
    full_dispersion: bool = expert(
        False,
        description="Solve the cross terms of the dispersion in the matrix (NCRS), which takes more "
        "memory. Else they go on the right hand side.",
    )

    ties = (needs("relaxation", ("preconditioner", "ssor")),)


class Options(SoluteOptions):
    """[transport.<label>] with solver = "mt3dms": one solute behind a MODFLOW-NWT flow.

    The label of the table names the solute in the store.
    """

    solver: Literal["mt3dms"] = "mt3dms"

    # TVD by default: the ULTIMATE scheme keeps a solute front sharp, the upstream one
    # smears it over a cell at every step.
    scheme: Literal["upstream", "central", "TVD"] = expert(
        "TVD", description="Advection: robust, least diffusive, or sharp fronts."
    )
    dry_share: float = expert(
        0.01,
        ge=0,
        lt=1,
        unit="-",
        description="Saturated share of the thickness of a cell under which the cell is dry for the "
        "transport (THKMIN).",
    )
    keep_dry_mass: bool = expert(
        True,
        description="A cell that dries keeps its solute and gives it back when it rewets (DRYCell). "
        "Without it MT3D-USGS takes a dried cell out of the transport.",
    )
    cross_dispersion: bool = expert(
        True,
        description="Compute the cross terms of the dispersion. Without them (NOCROSS) no concentration "
        "goes below zero, and a plume across the grid spreads wrong.",
    )
    time_steps: TransportSteps = expert(
        TransportSteps(), description="How a time step of the flow is cut for the transport."
    )
    linear_solve: LinearSolve = expert(LinearSolve(), description="When the linear solver stops.")

    @model_validator(mode="after")
    def _the_steps_are_read(self) -> Options:
        """time_steps.growth and time_steps.longest need the scheme upstream or central, since TVD takes
        its step from the Courant number alone."""
        steps = self.time_steps
        if self.scheme == "TVD" and (steps.growth != 1.0 or steps.longest is not None):
            raise ValueError(
                'time_steps.growth and time_steps.longest need scheme = "upstream" or "central"'
            )
        return self


# %% building
def flow_options(options: nwt.Options) -> nwt.Options:
    """The options of the NWT flow this transport needs: the LMT link file on, nothing else.

    Parameters
    ----------
    options : nwt.Options
        Options of the flow solver, from `[solver]`.

    Returns
    -------
    nwt.Options
        Copy that writes the LMT link file.
    """
    return options.model_copy(update={"link": "mt3d_link.ftl"})


def _flopy_transport(
    model: Model,
    options: Options,
    flow: Sim,
    porosity: np.ndarray,
    folder: Path,
    sim_name: str,
    label: str,
) -> object:
    """Build the flopy MT3D-USGS model of one solute in `folder`, beside the link file.

    Parameters
    ----------
    model : Model
        Model of the flow the solute follows.
    options : Options
        Options of the solute, from `[transport.<label>]`.
    flow : Sim
        Solved flow run, for its flopy model and link file name.
    porosity : np.ndarray
        Porosity of each cell, (nlay, n), from `solvers.transport.porosity_of`.
    folder : Path
        Work folder of the transport, which holds the link file. From `solvers.work_folder`.
    sim_name : str
        Name of the MT3D model, the stem of its files. From `solvers.modflow_nwt.flow.safe_name`.
    label : str
        Name of the solute. Set in `solvers.modflow_nwt.solute.build`.

    Returns
    -------
    object
        The MT3D-USGS model in memory.
    """
    import flopy

    mf = flow.native["flopy"]
    nrow, ncol = model.grid.shape
    nlay, n = model.column.botm.shape
    t = model.time
    perlen = lengths(t)
    nper = int(perlen.size)
    link = flow.options.link or "mt3d_link.ftl"
    mt = flopy.mt3d.Mt3dms(
        modflowmodel=mf,
        modelname=sim_name,
        version="mt3d-usgs",
        model_ws=str(folder),
        exe_name=str(bin_dir() / binary_name("mt3dusgs")),
        ftlfilename=link,
        namefile_ext="mtnam",
        verbose=False,
        ftlfree=False,
    )
    flopy.mt3d.Mt3dBtn(
        mt,
        nlay=nlay,
        nrow=nrow,
        ncol=ncol,
        delr=np.asarray(mf.dis.delr.array, dtype=float),
        delc=np.asarray(mf.dis.delc.array, dtype=float),
        nper=nper,
        nprs=nper,  # one saved concentration per period, at its end
        nstp=np.asarray(t.nstp, dtype=np.int64),
        perlen=perlen,
        prsity=np.asarray(porosity, dtype=float).reshape(nlay, nrow, ncol),
        sconc=options.initial_concentration,
        laycon=np.ones(nlay, dtype=int),
        ncomp=1,
        mcomp=1,
        tsmult=np.asarray(t.tsmult, dtype=float),
        nprmas=0,
        thkmin=options.dry_share,
        icbund=1,
        timprs=None,  # `write_times` adds them with all their digits
        ssflag=["True" if steady else " " for steady in t.steady],
        species_names=label,
        cinact=INACTIVE_CONCENTRATION,
        Legacy99Stor=True,
        NoWetDryPrint=True,
        MFStyleArr=True,
        savucn=True,
        DRYCell=options.keep_dry_mass,
        chkmas=False,  # the listing holds the same budget
        mxstrn=options.time_steps.most,
        dt0=options.time_steps.first or 0,
        ttsmult=options.time_steps.growth,
        ttsmax=options.time_steps.longest or 0,
        unitnumber=None,
        tunit="S",
        lunit="M",
        munit="KG",
    )
    mixelm, nadvfd = SCHEMES[options.scheme]
    flopy.mt3d.Mt3dAdv(mt, mixelm=mixelm, nadvfd=nadvfd, percel=options.time_steps.courant)
    flopy.mt3d.Mt3dDsp(
        mt,
        al=options.disp_long,
        trpt=options.disp_transh,
        trpv=options.disp_transv,
        dmcoef=options.diffusion,
        nocross=not options.cross_dispersion,
    )
    flopy.mt3d.Mt3dRct(
        mt,
        isothm=0,  # no sorption
        ireact=REACTION_ORDERS[options.react_order],
        igetsc=0,
        rhob=None,
        rc1=decay_per_s(options),
    )
    crch = None
    conc = transport.recharge_concentration(options, model)
    if nwt.writes_recharge(model):
        # the recharge brings the solute in every period, the first one included
        crch = {kper: np.full((nrow, ncol), float(conc[kper])) for kper in range(nper)}
    flopy.mt3d.Mt3dSsm(mt, crch=crch, mxss=None)
    flopy.mt3d.Mt3dGcg(
        mt,
        mxiter=options.linear_solve.outer_iterations,
        iter1=options.linear_solve.inner_iterations,
        isolve=PRECONDITIONERS[options.linear_solve.preconditioner],
        cclose=options.linear_solve.closure,
        accl=options.linear_solve.relaxation
        if options.linear_solve.preconditioner == "ssor"
        else 1,
        ncrs=int(options.linear_solve.full_dispersion),
    )
    return mt


def foresee(model: Model, options: Options, label: str = TRANSPORT) -> None:
    """Refuse, before the flow is solved, a porosity or a concentration MT3DMS cannot take.

    Parameters
    ----------
    model : Model
        Model of the flow the solute follows.
    options : Options
        Options of the solute, from `[transport.<label>]`.
    label : str, optional
        Name of the `[transport.<label>]` table, written in the refusal.
    """
    transport.require_porosity(options.porosity, model, label)
    transport.recharge_concentration(options, model)


def build(model: Model, options: Options, call: Call, upstream=(), label: str | None = None) -> Sim:
    """Build the MT3D-USGS deck of the solved NWT flow in `upstream`, in memory.

    Parameters
    ----------
    model : Model
        Model of the flow the solute follows.
    options : Options
        Options of the solute, from `[transport.<label>]`.
    call : Call
        Bounds and working folder of this run.
    upstream : tuple, optional
        The one Sim of the solved flow.
    label : str | None, optional
        Name of the `[transport.<label>]` table, the solute in the store. None writes "solute".

    Returns
    -------
    Sim
        Sim of the transport, in memory in its work folder.

    Raises
    ------
    SolverError
        When the mesh is not regular or there is not one solved flow with a folder.
    """
    if model.grid.engine != "regular" or model.grid.shape is None:
        raise SolverError(
            f"mt3dms builds its grid on a regular raster, and this mesh engine is "
            f'{model.grid.engine!r}: write [mesh] engine = "regular"',
            code="E407",
        )
    if len(upstream) != 1 or upstream[0].folder is None:
        raise SolverError(
            "mt3dms follows one solved flow and reads its link file, give upstream=(sim,) "
            "with the Sim of a run",
            code="E407",
        )
    flow = upstream[0]
    solute = label or "solute"
    name = f"{flow.native['name']}_mt"
    sim_name = nwt.safe_name(name)
    porosity = transport.porosity_of(options.porosity, model, solute)
    transport.warn_if_all_decays(options, model)
    with work_folder(call, name) as folder:
        link = Path(flow.folder) / (flow.options.link or "mt3d_link.ftl")
        bring([link], folder)
        mt = _flopy_transport(model, options, flow, porosity, folder, sim_name, solute)
    native = {
        "name": name,
        "sim_name": sim_name,
        "label": solute,
        "flow_options": upstream[0].options,
        "flopy": mt,
        "porosity": porosity,
        "exe": bin_dir() / binary_name("mt3dusgs"),
    }
    return Sim(
        model=model, options=options, call=call, solver=__name__, native=native, folder=folder
    )


# %% writing and running
def ten_columns(value: float) -> str:
    """The number in ten characters, with as many digits as they hold.

    Parameters
    ----------
    value : float
        Number to write in the fixed format, such as a time in s. From `Model.time` or set in
        `solvers.modflow_nwt.solute.write_times`.

    Returns
    -------
    str
        The number right-aligned in ten characters.

    Raises
    ------
    SolverError
        When the number does not fit.
    """
    for digits in range(COLUMN_WIDTH, 0, -1):
        text = f"{value:.{digits}G}"
        if len(text) <= COLUMN_WIDTH:
            return text.rjust(COLUMN_WIDTH)
    raise SolverError(f"the time {value:g} s does not fit in the BTN file of MT3DMS", code="E405")


def write_times(btn: Path, model: Model) -> None:
    """Write the period lengths and the saved times of the BTN file with all their digits.

    flopy keeps four to six digits, so a calendar of months saves its concentrations some
    hundreds of seconds before the end of a period, a period that is not a round number of
    seconds no longer matches the link file of the flow, and a leap year takes eleven
    characters and shifts its line. The end of the file holds, after the number of saved
    times, one line of observations, one of mass prints, then two lines per period, the first
    with its length, its steps, their multiplier and its steady flag.

    Parameters
    ----------
    btn : Path
        BTN file written by flopy, rewritten in place. Set in `solvers.modflow_nwt.solute.run`.
    model : Model
        Model of the flow the solute follows. From `Sim.model`.
    """
    t = model.time
    perlen = lengths(t)
    lines = btn.read_text(encoding="utf-8").splitlines()
    periods = len(lines) - 2 * perlen.size
    for k, length in enumerate(perlen):
        steady = " True" if t.steady[k] else ""
        lines[periods + 2 * k] = (
            f"{ten_columns(length)}{t.nstp[k]:{COLUMN_WIDTH}d}{ten_columns(t.tsmult[k])}{steady}"
        )
    ends = [ten_columns(end) for end in np.cumsum(perlen)]
    saved = ["".join(ends[k : k + 8]) for k in range(0, len(ends), 8)]  # 8F10.0
    lines[periods - 2 : periods - 2] = saved
    btn.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _listing(folder: Path, sim_name: str) -> str:
    """The text of the MT3D-USGS listing file.

    Parameters
    ----------
    folder : Path
        Folder of the transport. From `Sim.folder`.
    sim_name : str
        Name of the MT3D model. From `Sim.native`.

    Returns
    -------
    str
        Text of the listing file.
    """
    return (Path(folder) / f"{sim_name}.list").read_text(encoding="utf-8", errors="replace")


def run(sim: Sim, on_step=None) -> Sim:
    """Write the input files if needed, run `mt3dusgs` in its folder, refuse a truncated run.

    Parameters
    ----------
    sim : Sim
        Built transport, from `solvers.modflow_nwt.solute.build`.
    on_step : Callable | None, optional
        Not used.

    Returns
    -------
    Sim
        The same Sim, once solved.

    Raises
    ------
    SolverError
        When MT3D-USGS fails or a period needs more than `most` transport steps.
    """
    native = sim.native
    folder = sim.folder
    if not native.get("written"):
        native["flopy"].write_input()
        write_times(folder / f"{native['sim_name']}.btn", sim.model)
        native["written"] = True
    limit = time_limit(sim.native["flow_options"], sim.call)
    args = [native["exe"], f"{native['sim_name']}.mtnam"]
    try:
        native["stdout"] = execute(args, folder, sim.call, limit, "MT3D-USGS", "program completed")
    except SolverError as error:
        if error.code == "E401" and MXSTRN_EXCEEDED in _listing(folder, native["sim_name"]):
            raise SolverError(
                f"MT3D-USGS stopped after {sim.options.time_steps.most} transport steps (MXSTRN) in "
                f"a stress period, before its end; raise [transport.{native['label']}.time_steps] "
                "most, shorten the periods or take larger cells",
                code="E401",
            ) from error
        raise
    native["ran"] = True
    return sim


# %% mass budgets
def _concentration_reader(sim: Sim, ucn) -> tuple[list[float], object]:
    """(saved times in s, a function giving the masked concentration (nlay, n) of time k).

    Parameters
    ----------
    sim : Sim
        Solved transport, from `solvers.modflow_nwt.solute.run`.
    ucn : flopy.utils.UcnFile
        Open concentration file of the run. Set in `solvers.modflow_nwt.solute.read`.

    Returns
    -------
    times : list[float]
        Saved time at the end of each period, in s.
    read : object
        Function that gives the concentration (nlay, n) of the time k, NaN where inactive or dried.

    Raises
    ------
    SolverError
        When the saved times do not reach the end of each period.
    """
    model = sim.model
    nlay, n = model.column.botm.shape
    ends = np.cumsum(lengths(model.time))
    saved = np.asarray(ucn.get_times(), dtype=float)
    nearest = saved[np.abs(saved[:, None] - ends[None, :]).argmin(axis=0)]
    # the times of the file are in single precision
    if not np.allclose(nearest, ends, rtol=1.0e-6, atol=1.0e-3):
        raise SolverError(
            f"the concentrations were saved until {saved[-1]:g} s and the run ends at "
            f"{ends[-1]:g} s, the transport stopped early; read its listing",
            code="E406",
        )
    times = [float(t) for t in nearest]
    inactive = np.asarray(model.column.idomain) <= 0

    def read(k: int) -> np.ndarray:
        """Read the concentration of one saved time.

        Parameters
        ----------
        k : int
            Index of the period.

        Returns
        -------
        np.ndarray
            Concentration, (nlay, n), in kg/m3, NaN where inactive or dried.
        """
        block = np.asarray(ucn.get_data(totim=times[k]), dtype=float).reshape(nlay, n)
        block[block >= INACTIVE_CONCENTRATION / 2.0] = np.nan  # inactive or dried cell
        block[inactive] = np.nan
        return block

    return times, read


def period_mass_budgets(listing: str, n_periods: int) -> np.ndarray:
    """The solute budget of each period from the listing, (nper, 4) in kg.

    The columns are the total in, the total out, the mass the storage gives and the mass it
    takes. MT3D-USGS prints sums since the start of the run, so a period is the difference of
    two sums. It splits the storage in two rows, the water that the moving water table frees and
    the change of the concentration; the mass a cell stores is both.

    Parameters
    ----------
    listing : str
        Text of the MT3D-USGS listing file. From `solvers.modflow_nwt.solute._listing`.
    n_periods : int
        Number of stress periods. From `time.lengths`.

    Returns
    -------
    np.ndarray
        Budget of each period, (nper, 4), in kg: total in, total out, from storage, into storage.

    Raises
    ------
    SolverError
        When a period has no mass budget.
    """
    since_start = np.full((n_periods, 4), np.nan)
    for block in listing.split(BUDGET_TITLE)[1:]:
        period = int(_BUDGET_PERIOD.search(block)[1]) - 1
        rows = {name.strip(): (float(i), -float(o)) for name, i, o in _BUDGET_ROW.findall(block)}
        stored = np.sum([rows[name] for name in STORAGE_ROWS if name in rows], axis=0)
        since_start[period] = (*rows["[TOTAL]"], *stored)  # the last one of a period stays
    if np.isnan(since_start).any():
        raise SolverError(
            "the MT3D-USGS listing has no mass budget for some stress periods, the run stopped early",
            code="E406",
        )
    return np.diff(since_start, axis=0, prepend=np.zeros((1, 4)))


def largest_mass(model: Model, options: Options, porosity: np.ndarray) -> float:
    """The solute the aquifer would hold, full, at the largest concentration given to it, kg.

    Parameters
    ----------
    model : Model
        Model of the flow the solute follows. From `Sim.model`.
    options : Options
        Options of the solute, from `[transport.<label>]`.
    porosity : np.ndarray
        Porosity of each cell, (nlay, n), from `solvers.transport.porosity_of`.

    Returns
    -------
    float
        Solute mass of the full aquifer at the largest concentration, in kg.
    """
    interfaces = np.vstack([model.column.top[None, :], model.column.botm])
    volume = -np.diff(interfaces, axis=0) * np.asarray(model.grid.area)
    active = np.asarray(model.column.idomain) > 0
    concentration = max(
        options.initial_concentration, *transport.recharge_concentration(options, model)
    )
    return concentration * float((porosity * volume)[active].sum())


def mass_balance(listing: str, perlen: np.ndarray, largest: float, solute: str = "solute"):
    """The solute rows of the `mass_balance` table, kg/s, one per stress period.

    Under `NOISE_SHARE` of the `largest` mass (kg) the totals are round-off and the error is 0.

    Parameters
    ----------
    listing : str
        Text of the MT3D-USGS listing file. From `solvers.modflow_nwt.solute._listing`.
    perlen : np.ndarray
        Length of each period, in s. From `time.lengths`.
    largest : float
        Largest solute mass in kg, from `solvers.modflow_nwt.solute.largest_mass`.
    solute : str, optional
        Name of the solute, written in the `quantity` column. From `Sim.native`.

    Returns
    -------
    pandas.DataFrame
        Rows of `mass_balance`, one per period, in kg/s.
    """
    import pandas as pd

    rates = period_mass_budgets(listing, perlen.size) / perlen[:, None]
    total_in, total_out, storage_in, storage_out = rates.T
    return pd.DataFrame(
        {
            "timestep": np.arange(perlen.size),
            "quantity": str(solute),
            "total_in": total_in,
            "total_out": total_out,
            "storage_in": storage_in,
            "storage_out": storage_out,
            "percent_error": [
                percent_error(i, o, i - o) if max(i, o) * dt > NOISE_SHARE * largest else 0.0
                for i, o, dt in zip(total_in, total_out, perlen, strict=True)
            ],
            "unit": SOLUTE_UNIT,
        }
    )


# %% reading the results
def read(sim: Sim, store, keep: frozenset[str] | None = None) -> None:
    """Hand the concentration and the solute mass balance of a run to the store.

    Parameters
    ----------
    sim : Sim
        Solved transport, from `solvers.modflow_nwt.solute.run`.
    store : Store
        Store of the run that receives the results.
    keep : frozenset[str] | None, optional
        Names of the outputs to keep, None for all.

    Raises
    ------
    SolverError
        When the Sim did not run.
    """
    native = sim.native
    if not native.get("ran"):
        raise SolverError(f"{native['name']} did not run yet, call run first", code="E406")
    import flopy.utils.binaryfile as bf

    model = sim.model
    perlen = lengths(model.time)
    ucn = bf.UcnFile(str(sim.folder / CONCENTRATION_FILE))
    try:
        times, read_slice = _concentration_reader(sim, ucn)
        written = set(WRITES) if keep is None else keep
        if "concentration" in written:
            transport.write_concentration(
                store, sim.native["label"], len(times), read_slice, transport_name=TRANSPORT
            )
        if "mass_balance" in written:
            listing = _listing(sim.folder, native["sim_name"])
            largest = largest_mass(model, sim.options, native["porosity"])
            store.write_table(
                "mass_balance", mass_balance(listing, perlen, largest, solute=sim.native["label"])
            )
    finally:
        ucn.close()


# %% registry
SCHEMES = {
    "TVD": (-1, 0),  # the ULTIMATE scheme, sharp fronts
    "upstream": (0, 1),  # finite differences, first order upwind
    "central": (0, 2),  # finite differences, central
}
"""Advection scheme of [transport.mt3dms] -> (MIXELM, NADVFD) of the ADV package."""

PRECONDITIONERS = {"jacobi": 1, "ssor": 2, "cholesky": 3}
"""`preconditioner` of [linear_solve] -> ISOLVE of the GCG package."""

REACTION_ORDERS = {
    None: 0,  # no reaction
    1: 1,  # first-order decay in the dissolved phase
    0: 100,  # zero-order decay in the dissolved phase
}
"""react_order of [transport.mt3dms] -> IREACT of the RCT package."""
