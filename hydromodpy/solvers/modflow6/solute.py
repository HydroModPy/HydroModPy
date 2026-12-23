"""Transport of a solute by MODFLOW 6 (GWT), beside the flow it follows.

GWT solves, on the mesh of the flow and at every time step of the flow,

    d(n sat C)/dt = div(n sat D grad C) - div(q C) + q_s C_s - decay

with C the concentration (kg/m3), n the effective porosity (-), sat the saturated fraction
of the cell, D the dispersion tensor (m2/s, mechanical and molecular), q the specific
discharge of the flow (m/s), q_s the recharge (m/s) at the concentration C_s, and the decay
`decay_rate * n sat C` at first order or `decay_rate * n sat` at zero order (`decay_rate` in
kg/m3/s there). The pore velocity is v = q / n, so the porosity sets how fast the solute
moves, not the water. When the water table moves, the flow adds `Sy dh` of water and the
transport counts `n dh` of pore volume, so a large gap between Sy and n dilutes the solute
in a cell that rewets. At zero order the decay is a mass per volume per second removed from
every active cell whatever the concentration, and MODFLOW 6 reduces it in a cell that has no
solute left. This on-off rate makes the solve oscillate, see `Closure`, and leaves
a concentration that is zero to about 1e-4 of the largest one. See `solvers/transport.py` for the shared laws.

MODFLOW 6 solves the transport implicitly in time (backward Euler). The scheme adds its own
dispersion to the physical one: an upstream weighting of the advection spreads a front by
up to `v dx / 2` over a cell of size dx, and the implicit step by `v^2 dt / 2` over a step of
length dt. The numerical dispersion therefore depends on the mesh and on the time step of
the flow, not only on `disp_long`: for v = 1e-5 m/s, a cell of 20 m gives 1e-4 m and a step of
one day gives 4.3e-3 m. A cell without a head has no concentration either, both are NaN. With
the Newton option a dry cell keeps a head, under its bottom, so it keeps a concentration too, the
one of its last water: read the concentration where the head is above the bottom of the cell.
Water that leaves by a drain leaves at the concentration of its cell.

Only the recharge brings the solute: its concentration is `recharge_concentration`, one value
per stress period, written in an SPCA file that the SSM package reads. The solute is named by
the label of its [transport.<label>] table. Every other inflow (a
constant head, a well, a lake, a reach) enters at zero concentration, which is the default of
the SSM package. The water that evaporates leaves its solute in the cell, as MT3DMS does: SSM
takes the lower of zero and the cell concentration for EVT (its MIXED option), so the solute
concentrates where the water table is close to the ground.

The solute that leaves with the water of a lake, a reach or a water transfer (MVR) is an
outflow of the mass balance, and it does not come back: the store of the lake and the course of
the stream are not solved (LKT and SFT of MODFLOW 6), so their water enters the aquifer clean.
A run with lakes warns of it.

The linear solver of the transport is BICGSTAB, because the matrix of the advection is not
symmetric. Its closure is relative to the concentration scale of the run, see
`Closure`.

The keys of `sim.native`:

- `name`: the name of the run the flow wrote
- `sim_name`: the name of the GWT model, the run name plus `_mt_s1`, cut to 16 characters
- `files`: the run name plus `_mt_s1`, the stem of the files the transport writes
- `flow`: the Sim of the flow the transport follows
- `flopy`, `gwt`: the flopy simulation and its transport model

Reference: Langevin et al. (2022), USGS TM 6-A61, for GWT and its GWF6-GWT6 exchange.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import numpy as np

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.events import warn
from hydromodpy.model import Model
from hydromodpy.options import Numbers, expert
from hydromodpy.solvers import Sim, transport
from hydromodpy.solvers.modflow6 import coupled_transport, packages
from hydromodpy.solvers.modflow6 import results as out
from hydromodpy.solvers.transport import SoluteOptions, decay_per_s
from hydromodpy.store import mask_sentinels

KIND = "transport"
REQUIRES = (("flow", "modflow6"), ("field", "connection_flow"))
SUPPORTS = frozenset()
MESHES = frozenset({"regular", "triangle", "voronoi"})
COLUMN = None
MUTABLE = frozenset()
WRITES = ("concentration", "mass_balance")
BINARIES = ("mf6", "libmf6")

TRANSPORT = "modflow6_gwt"
"""The name of this transport in the [transport] section and in the messages."""

SUFFIX = "_mt_s1"
"""The suffix of the name of the GWT model beside its flow, one solute per run."""

SOLUTE_UNIT = "kg s-1"
"""The unit of the solute mass balance: concentrations in kg/m3 and flows in m3/s."""

MASS_BLOCK = "MASS BUDGET FOR ENTIRE MODEL AT END OF TIME STEP"
"""The title of one solute budget block of the GWT listing, one per time step."""

_FLOAT = re.compile(r"[-+]?\d+\.?\d*(?:[eE][-+]?\d+)?")
"""A number of the listing; the rates column of a budget line is its rightmost one."""


class Closure(Numbers):
    """When the solve of the concentration stops.

    A decay of order 0 stops when a cell runs out of solute, so the plain iterations jump between
    the two states and never close. A part of each change, over more iterations, closes.
    """

    concentration: float = expert(
        1.0e-8,
        gt=0,
        lt=1,
        unit="-",
        description="Closure as a share of the largest concentration given to the run, at the start "
        "or in the recharge. At 1e-3 the solve may stop with a front still off by 0.1 %.",
    )
    zero_order_step: float = expert(
        0.5,
        gt=0,
        le=1,
        unit="-",
        description="Share of each change that is kept from one iteration to the next, with a decay "
        "of order 0. A smaller one is surer to close and slower.",
    )
    zero_order_iterations: int = expert(
        500, ge=1, description="Outer iterations of a time step, with a decay of order 0."
    )


class Options(SoluteOptions):
    """[transport.<label>] with solver = "modflow6_gwt": one solute of the GWT model.

    Only the recharge brings the solute: `recharge_concentration` is its concentration, one
    value or one per stress period, applied in every period. Every other inflow (constant
    head, well, lake, reach) enters at zero concentration. The label of the table names the
    solute in the store.
    """

    solver: Literal["modflow6_gwt"] = "modflow6_gwt"
    scheme: Literal["upstream", "central", "TVD", "UTVD"] = expert(
        "upstream",
        description="Advection: robust, least diffusive, or sharp fronts. UTVD is the TVD made for a "
        "mesh that is not regular. On triangles only upstream gains from a finer mesh.",
    )
    closure: Closure = expert(Closure(), description="When the solve of the concentration stops.")
    dispersion_gradient: bool = expert(
        True,
        description="Compute the dispersion from the full gradient (XT3D). Without it (XT3D_OFF) the "
        "solve is faster and the spreading across the grid is less exact.",
    )
    step_crossing: float | None = expert(
        None,
        gt=0,
        unit="cell",
        unset="no limit",
        examples=[1.0],
        description="Most cells the solute may cross in one time step (ATS_PERCEL). It shortens the steps "
        "of the flow too, so it needs [solver] ats = true.",
    )


# --- the numbers the packages take ------------------------------------------------------------


def concentration_closure(options: Options, recharge_sconc: np.ndarray) -> float:
    """The closure of the linear solver of the transport, kg/m3.

    `recharge_sconc` is the concentration of the recharge of each period, (nper,). The
    closure is the share `[closure] concentration` of the largest of the start and of the recharge
    concentrations. With no solute at all the residual is zero, so the share itself
    closes the solve at once.

    Parameters
    ----------
    options : Options
        Options of the solute, from `[transport.<label>]`.
    recharge_sconc : np.ndarray
        Concentration of the recharge of each period, (nper,), in kg/m3, from
        `solvers.transport.recharge_concentration`.

    Returns
    -------
    float
        Closure of the linear solver, in kg/m3.
    """
    scale = max(float(options.initial_concentration), float(np.max(recharge_sconc, initial=0.0)))
    share = options.closure.concentration
    return share * scale if scale > 0.0 else share


def dispersivities(options: SoluteOptions) -> dict | None:
    """The arguments of the DSP package, or None for a pure advection.

    `disp_transh` and `disp_transv` are ratios of `disp_long`, so the horizontal transverse
    dispersivity is ath1 = disp_long * disp_transh and the vertical one atv = disp_long *
    disp_transv. Without dispersion or diffusion no DSP package is written, so MODFLOW 6
    does not assemble an all-zero dispersion tensor.

    Parameters
    ----------
    options : SoluteOptions
        Options of the solute, from `[transport.<label>]`.

    Returns
    -------
    dict | None
        Arguments of the DSP package, None without dispersion and diffusion.
    """
    if options.disp_long <= 0.0 and options.diffusion <= 0.0:
        return None
    return {
        "alh": options.disp_long,
        "ath1": options.disp_long * options.disp_transh,
        "atv": options.disp_long * options.disp_transv,
        "diffc": options.diffusion,
    }


def warn_of_clean_lakes(model: Model) -> None:
    """Warn that the water of a lake enters the aquifer clean, whatever the solute it received.

    Parameters
    ----------
    model : Model
        Model of the flow the solute follows.
    """
    if model.lakes:
        warn(
            "the concentration of the lakes is not solved: the solute that enters a lake leaves "
            "the balance, and the water of the lake enters the aquifer at zero concentration",
        )


# --- the solver contract ----------------------------------------------------------------------


def foresee(model: Model, options: Options, label: str = TRANSPORT) -> None:
    """Refuse, before the flow is solved, a porosity or a concentration GWT cannot take.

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
    """Add the GWT model beside the flow and write the whole simulation in a copy of its folder.

    The flow is solved again with the transport when the Sim runs, so the transport sees
    every step of the flow. The concentration of the recharge of each period goes in an SPCA
    file that the SSM package reads, and a second one says that the vapour is clean. `label`
    names the solute of the [transport.<label>] table in the store.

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
        Sim of the transport, written beside a copy of the flow.

    Raises
    ------
    SolverError
        When `step_crossing` is set without `[solver] ats`.
    """
    (flow,) = upstream
    solute = label or "solute"
    warn_of_clean_lakes(model)
    transport.warn_if_all_decays(options, model)
    porosity = transport.porosity_of(options.porosity, model, solute)
    recharge_sconc = transport.recharge_concentration(options, model)
    flow_options = flow.options
    if options.step_crossing is not None and not flow_options.ats:
        raise SolverError(
            f"[transport.{solute}] step_crossing needs an adaptive step, set [solver] ats = true",
            code="E405",
        )
    with coupled_transport.followed(flow, call, "gwt") as (simulation, disv):
        import flopy

        gwf_name = simulation.model_names[0]
        # the files of the transport carry the name of the run plus the suffix, the model
        # itself takes the 16 characters MODFLOW 6 accepts
        files = f"{flow.native['name']}{SUFFIX}"
        mt_name = packages.safe_name(files)
        gwt = flopy.mf6.ModflowGwt(simulation, modelname=mt_name, save_flows=True)
        dvclose = concentration_closure(options, recharge_sconc)
        solve = {**packages.ims_options(flow_options), "outer_maximum": flow_options.outer_maximum}
        solve["linear_acceleration"] = "BICGSTAB"  # CG diverges on the matrix of the advection
        if options.react_order == 0:
            solve |= {
                "under_relaxation": "SIMPLE",
                "under_relaxation_gamma": options.closure.zero_order_step,
                "outer_maximum": options.closure.zero_order_iterations,
            }
        ims = flopy.mf6.ModflowIms(
            simulation,
            print_option="NONE",
            complexity=flow_options.complexity.upper(),
            outer_dvclose=dvclose,
            inner_dvclose=dvclose,
            inner_maximum=flow_options.inner_maximum,
            filename=f"{mt_name}.ims",
            pname="IMS_GWT",
            csv_outer_output_filerecord=[f"{mt_name}.ims.outer.csv"],
            **solve,
        )
        simulation.register_ims_package(ims, [gwt.name])
        flopy.mf6.ModflowGwtdisv(gwt, **disv)
        flopy.mf6.ModflowGwtic(gwt, strt=options.initial_concentration)
        flopy.mf6.ModflowGwtadv(gwt, scheme=options.scheme, ats_percel=options.step_crossing)
        if (dsp := dispersivities(options)) is not None:
            if not options.dispersion_gradient:
                dsp["xt3d_off"] = True
            flopy.mf6.ModflowGwtdsp(gwt, **dsp)
        mst = {"porosity": porosity}
        if options.react_order == 0:
            mst |= {"zero_order_decay": True, "decay": decay_per_s(options)}
        elif options.react_order == 1:
            mst |= {"first_order_decay": True, "decay": decay_per_s(options)}
        flopy.mf6.ModflowGwtmst(gwt, **mst)
        sources = [("RCHA", f"{files}.spca")]
        if model.evaporation is not None:
            sources.append(("EVTA", f"{files}.evt.spca", "MIXED"))
        ssm = flopy.mf6.ModflowGwtssm(gwt, fileinput=sources)
        flopy.mf6.ModflowUtlspca(
            ssm,
            concentration={
                kper: float(recharge_sconc[kper]) for kper in range(recharge_sconc.size)
            },
            filename=f"{files}.spca",
            pname="spca_rch",
        )
        if model.evaporation is not None:
            flopy.mf6.ModflowUtlspca(
                ssm, concentration={0: 0.0}, filename=f"{files}.evt.spca", pname="spca_evt"
            )
        if model.transfers:
            # MODFLOW 6 refuses a transport beside a mover that has no transport of its own
            flopy.mf6.ModflowGwtmvt(gwt)
        every_step = flow_options.every_step
        flopy.mf6.ModflowGwtoc(
            gwt,
            concentration_filerecord=f"{files}.ucn",
            saverecord=[("CONCENTRATION", "ALL" if every_step else "LAST")],
            # one mass budget per time step in the listing, as the flow prints its own;
            # no budget file is written, the listing holds what `read` parses
            printrecord=[("BUDGET", "ALL")],
        )
        exchange = flopy.mf6.ModflowGwfgwt(
            simulation,
            exgtype="GWF6-GWT6",
            exgmnamea=gwf_name,
            exgmnameb=mt_name,
            filename=f"{files}.gwfgwt",
        )
        coupled_transport.write_beside(simulation, gwt, ims, exchange)
        native = {
            "name": flow.native["name"],
            "sim_name": mt_name,
            "files": files,
            "flow": flow,
            "label": solute,
            "flopy": simulation,
            "gwt": gwt,
        }
        folder = Path(simulation.simulation_data.mfpath.get_sim_path())
        sim = Sim(model, options, call, solver=__name__, native=native, folder=folder)
    return sim


def run(sim: Sim, on_step=None) -> Sim:
    """Solve the flow again with the transport in it, in the folder of the transport.

    `on_step` is not replayed here: the flow this transport follows already showed every
    step, and the solve is the same one again.

    Parameters
    ----------
    sim : Sim
        Built transport, from `solvers.modflow6.solute.build`.
    on_step : Callable | None, optional
        Not used, the flow already showed every step.

    Returns
    -------
    Sim
        The same Sim, once solved.
    """
    coupled_transport.play_both(sim)
    return sim


def read(sim: Sim, store, keep: frozenset[str] | None = None) -> None:
    """Store the concentration at the end of each saved period and the solute mass balance.

    The concentration is stored on the time axis of the flow, one slice per saved time, as
    the heads are. `keep` limits what is stored to the names it holds.

    Parameters
    ----------
    sim : Sim
        Solved transport, from `solvers.modflow6.solute.run`.
    store : Store
        Store of the run that receives the results.
    keep : frozenset[str] | None, optional
        Names of the outputs to keep, None for all.

    Raises
    ------
    SolverError
        When the flow did not run.
    """

    def kept(name: str) -> bool:
        """Tell whether an output is stored.

        Parameters
        ----------
        name : str
            Name of an output.

        Returns
        -------
        bool
            True when `keep` is None or holds the name.
        """
        return keep is None or name in keep

    flow = sim.native["flow"]
    if "means" not in flow.native or "heads" not in flow.native:
        raise SolverError(f"{sim.native['name']} did not run yet, call run first", code="E406")
    if kept("concentration"):
        _write_concentration(sim, store, flow)
    if kept("mass_balance"):
        _write_mass_balance(sim, store, flow)


def _write_concentration(sim: Sim, store, flow: Sim) -> None:
    """The concentration (T, nlay, n) of the ucn file, NaN in a cell without a head.

    Parameters
    ----------
    sim : Sim
        Solved transport, from `solvers.modflow6.solute.run`.
    store : Store
        Store of the run that receives the concentration.
    flow : Sim
        Sim of the flow, for its heads and saved times. From `Sim.native`.

    Raises
    ------
    SolverError
        When the ucn file is missing or its times differ from those of the flow.
    """
    import flopy

    nlay, n = sim.model.column.botm.shape
    ucn = sim.folder / f"{sim.native['files']}.ucn"
    if not ucn.is_file():
        raise SolverError(
            f"the transport {sim.native['name']} wrote no {ucn.name}, read the listing in "
            f"{sim.folder}",
            code="E406",
        )
    idomain = np.asarray(sim.model.column.idomain)
    heads = np.asarray(flow.native["heads"], dtype=float)
    saved = np.asarray(flow.native["times"], dtype=float)
    file = flopy.utils.HeadFile(str(ucn), text="CONCENTRATION", precision="double")

    def at(k: int) -> np.ndarray:
        """The concentration at the saved time k, NaN where the flow has no head.

        Parameters
        ----------
        k : int
            Index of the saved time.

        Returns
        -------
        np.ndarray
            Concentration, (nlay, n), in kg/m3, NaN where the flow has no head.
        """
        empty = (idomain <= 0) | ~np.isfinite(mask_sentinels(heads[k]))
        return np.where(empty, np.nan, file.get_data(totim=times[k]).reshape(nlay, n))

    try:
        times = np.asarray(file.get_times(), dtype=float)
        if times.size != saved.size or not np.allclose(times, saved, rtol=1e-9, atol=1e-3):
            raise SolverError(
                f"{ucn.name} holds {times.size} slices for {saved.size} saved times, "
                "run the simulation again",
                code="E406",
            )
        transport.write_concentration(
            store, sim.native["label"], times.size, at, transport_name=TRANSPORT
        )
    finally:
        file.close()


def _write_mass_balance(sim: Sim, store, flow: Sim) -> None:
    """The solute mass balance of the GWT listing, averaged over each saved period, kg/s.

    Parameters
    ----------
    sim : Sim
        Solved transport, from `solvers.modflow6.solute.run`.
    store : Store
        Store of the run that receives the mass balance.
    flow : Sim
        Sim of the flow, for its time steps and saved times. From `Sim.native`.

    Raises
    ------
    SolverError
        When the listing has another number of budgets than there are time steps.
    """
    import pandas as pd

    from hydromodpy.budget import percent_error

    listing = sim.folder / f"{sim.native['sim_name']}.lst"
    steps = mass_budget_rows(listing)
    step_ends = np.asarray(flow.native["means"].step_ends, dtype=float)
    if steps.shape[0] != step_ends.size:
        raise SolverError(
            f"{listing.name} holds {steps.shape[0]} budgets for {step_ends.size} time steps, "
            "run the simulation again",
            code="E406",
        )
    _, means = out.on_saved_times(step_ends, steps, np.asarray(flow.native["times"], dtype=float))
    store.write_table(
        "mass_balance",
        pd.DataFrame(
            {
                "timestep": np.arange(means.shape[0]),
                "quantity": str(sim.native["label"]),
                "total_in": means[:, 0],
                "total_out": means[:, 1],
                "storage_in": means[:, 3],
                "storage_out": means[:, 4],
                "percent_error": [
                    percent_error(i, o, d)
                    for i, o, d in zip(means[:, 0], means[:, 1], means[:, 2], strict=True)
                ],
                "unit": SOLUTE_UNIT,
            }
        ),
    )


def mass_budget_rows(listing: Path) -> np.ndarray:
    """The solute budget of each time step of the GWT listing, (steps, 5), rates in kg/s.

    The columns are the total in, the total out, in minus out, then the storage in and the
    storage out: the mass the aquifer releases is an inflow and the mass it takes is an
    outflow, the convention of the water balance. The rates column of a budget line is its
    rightmost number.

    Parameters
    ----------
    listing : Path
        Listing file of the transport model. Set in `solvers.modflow6.solute._write_mass_balance`.

    Returns
    -------
    np.ndarray
        Budget of each time step, (steps, 5): total in, total out, in minus out, storage in, storage
        out, in kg/s.

    Raises
    ------
    SolverError
        When the listing is gone or holds no solute mass budget.
    """
    if not listing.is_file():
        raise SolverError(
            f"the GWT listing {listing} is gone, set [run] keep_solver_files = true",
            code="E406",
        )
    text = listing.read_text(encoding="utf-8", errors="replace")
    rows: list[list[float]] = []
    for block in text.split(MASS_BLOCK)[1:]:
        totals = [0.0, 0.0, 0.0]
        storage = [0.0, 0.0]
        side = 0
        found = False
        for line in block.splitlines():
            if line.strip().startswith("OUT:"):
                side = 1
                continue
            label, sep, rest = line.partition("=")
            if not sep:
                continue
            numbers = _FLOAT.findall(rest)
            if not numbers:
                continue
            rate = float(numbers[-1])
            label = " ".join(label.split())
            if label == "TOTAL IN":
                totals[0], found = rate, True
            elif label == "TOTAL OUT":
                totals[1], found = rate, True
            elif label == "IN - OUT":
                totals[2], found = rate, True
            elif label.startswith("STORAGE"):
                storage[side] += rate
        if found:
            rows.append([*totals, *storage])
    if not rows:
        raise SolverError(
            f"{listing.name} holds no solute mass budget, read it for the reason",
            code="E406",
        )
    return np.asarray(rows, dtype=float)
