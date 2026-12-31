"""The `Model` written as the packages of MODFLOW 6, and the options of the solver.

MODFLOW 6 solves, by control volumes on a layered mesh of polygons (DISV),

    div(K sat grad h) + q = Ss sat dh/dt + Sy d(sat)/dt

with h the head (m), K the conductivity tensor (m/s), sat the saturated fraction of the
cell, Ss (1/m) and Sy (-) the storage, and q the recharge, wells, drains, fixed heads, lakes
and reaches (m3/s per m3 of aquifer). This file writes these terms from the `Model`, which is
in SI already.

Each term is a package, a text file of its own. One function writes each, in this order:

    TDIS, ATS       the periods and the time steps                     write_time
    IMS             the solution of the linear system                  write_matrix_solver
    DISV            the mesh, the layers and the active cells          disv_arguments
    IC              the head the run starts from                       start_head
    NPF             K, its tensor, and how water crosses a face        write_conductivity
    STO             Ss and Sy                                          write_storage
    RCHA, EVTA      the recharge and the uptake from the water table   write_recharge, write_evaporation
    CHD, DRN        the fixed heads and the drains                     write_fixed_heads, write_drains
    WEL, HFB        the wells and the walls                            write_wells, write_barriers
    LAK             the lakes                                          write_lakes, in `lakes.py`
    SFR             the rivers, reach by reach                         write_streams, in `streams.py`
    MVR             the water moved between drains, lakes and reaches  write_transfers
    OC              what the run saves                                 write_outputs

`assemble` calls them and gives the simulation in memory, `write` puts it in its folder.

Two options change the scheme. Newton-Raphson (the default) weights the conductance by the
upstream saturation, so a cell can dry and rewet. XT3D computes the full gradient at each
face; a tilted tensor needs it, and so does a mesh of triangles, whose faces are not
perpendicular to the line between two centres.

Two numbers written here are not the ones of the Model, both in the first layer. Its top is
raised so that Newton gives the right flow on a slope, `computational_top` says why. With
several layers its K33 is raised as much, so that the vertical flow does not change, except for
a tilted tensor, see `vertical_conductivity`.

Counting starts at 0 here as in the Model. flopy adds 1 when it writes the files.
References: Langevin et al. (2017), USGS TM 6-A55; Provost et al. (2017), TM 6-A56 for XT3D.
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
from pathlib import Path

import numpy as np

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.events import warn
from hydromodpy.grid import Grid, geometry
from hydromodpy.mesh.quality import edge_nonorthogonality
from hydromodpy.model import Model
from hydromodpy.model import column as columns
from hydromodpy.model.boundaries import Drain, FixedHead, GeneralHead, merge_fixed_heads
from hydromodpy.model.initial import (
    PriorState,
    SolvedState,
    restart_heads,
    start_heads,
)
from hydromodpy.model.properties import k33_of
from hydromodpy.platform import WINDOWS_PATH_LIMIT, bin_dir, binary_name
from hydromodpy.solvers import (
    Sim,
)
from hydromodpy.solvers.modflow6 import results as out
from hydromodpy.solvers.modflow6.lakes import lake_rules, write_lakes
from hydromodpy.solvers.modflow6.options import (
    NEWTON_DAMPING,
    FullGradient,
    Options,
    terms_against_xt3d,
)
from hydromodpy.solvers.modflow6.streams import write_streams
from hydromodpy.time import lengths

FLOAT_DECIMALS = 15
FLOAT_WIDTH = 24
"""Digits of a number in the input files. flopy writes 9 digits by default, which moves a
vertex by up to 5 mm in Lambert-93 (northings near 6.8e6 m); 16 digits are exact to 1e-15."""

STRUCTURE_LOCK = threading.Lock()
"""flopy fills a shared description of the packages at its first use, without a lock."""

# %% time and linear system (TDIS, ATS, IMS)


def write_time(sim, model: Model, options: Options) -> None:
    """Write TDIS and, when asked, ATS.

    TDIS holds the length of each period in s, its number of steps and how they grow. ATS cuts the
    step that fails.

    Parameters
    ----------
    sim : flopy.mf6.MFSimulation
        Simulation that receives the packages. Set in `solvers.modflow6.packages.assemble`.
    model : Model
        Model of the run.
    options : Options
        Options of the solver, from `[solver]`.
    """
    import flopy

    time, seconds = model.time, lengths(model.time)
    tdis = flopy.mf6.ModflowTdis(
        sim,
        nper=seconds.size,
        perioddata=list(
            zip(seconds.tolist(), time.nstp.tolist(), time.tsmult.tolist(), strict=True)
        ),
        time_units="seconds",
        start_date_time=str(time.start.astype("datetime64[s]")) if time.dated else None,
    )
    if options.ats and (rows := ats_perioddata(seconds, time.nstp, time.steady, options)):
        flopy.mf6.ModflowUtlats(tdis, maxats=len(rows), perioddata=rows)


def ats_perioddata(
    perlen: np.ndarray, nstp: np.ndarray, steady: np.ndarray, options: Options
) -> list[tuple[int, float, float, float, float, float]]:
    """The adaptive time step of each transient period: a step that fails is cut and retried.

    Rows are (period, first step, least step, longest step, growth, cut), steps in s.

    Parameters
    ----------
    perlen : np.ndarray
        Length of each period, in s. From `time.lengths`.
    nstp : np.ndarray
        Number of steps of each period. From `Model.time`.
    steady : np.ndarray
        True for the steady periods, which get no row. From `Model.time`.
    options : Options
        Options of the solver, from `[solver]`.

    Returns
    -------
    list[tuple[int, float, float, float, float, float]]
        Rows (period, first step, least step, longest step, growth, cut), steps in s.
    """
    step = np.asarray(perlen, dtype=float) / np.asarray(nstp, dtype=float)
    numbers = options.time_steps
    return [
        (
            i,
            float(numbers.first or step[i]),
            float(options.ats_dtmin),
            float(numbers.longest or step[i]),
            numbers.growth,
            numbers.cut,
        )
        for i in np.flatnonzero(~np.asarray(steady, dtype=bool)).tolist()
    ]


def write_matrix_solver(sim, options: Options, name: str, xt3d: bool):
    """IMS: the closures, in m of head, and the iterations of the linear system. Returns it.

    Parameters
    ----------
    sim : flopy.mf6.MFSimulation
        Simulation that receives the package. Set in `solvers.modflow6.packages.assemble`.
    options : Options
        Options of the solver, from `[solver]`.
    name : str
        Name of the simulation, used in the file names. From `solvers.modflow6.packages.safe_name`.
    xt3d : bool
        True when the flow takes the full gradient, from `solvers.modflow6.packages.xt3d_enabled`.

    Returns
    -------
    flopy.mf6.ModflowIms
        IMS package written.
    """
    import flopy

    complexity = ims_complexity(options, xt3d)
    return flopy.mf6.ModflowIms(
        sim,
        print_option="NONE",
        complexity=complexity,
        outer_dvclose=options.outer_dvclose,
        inner_dvclose=options.inner_dvclose,
        outer_maximum=options.outer_maximum,
        inner_maximum=options.inner_maximum,
        filename=f"{name}_gwf.ims",
        pname="IMS_GWF",
        csv_outer_output_filerecord=[f"{name}_gwf.ims.outer.csv"],
        **(newton_damping(options, complexity) | ims_options(options)),
    )


def ims_complexity(options: Options, xt3d: bool) -> str:
    """Give the preset of the linear solver, in the case MODFLOW 6 writes.

    SIMPLE is raised for the matrices it cannot solve.

    Parameters
    ----------
    options : Options
        Options of the solver, from `[solver]`.
    xt3d : bool
        True when the flow takes the full gradient. From `solvers.modflow6.packages.xt3d_enabled`.

    Returns
    -------
    str
        `SIMPLE`, `MODERATE` or `COMPLEX`.
    """
    if options.complexity != "simple":
        return options.complexity.upper()
    if xt3d:
        return "COMPLEX"
    return "MODERATE" if options.newton else "SIMPLE"


def newton_damping(options: Options, complexity: str) -> dict:
    """Give what replaces the preset COMPLEX in a Newton solve, see `options.NEWTON_DAMPING`.

    Parameters
    ----------
    options : Options
        Options of the solver, from `[solver]`.
    complexity : str
        Preset written, from `solvers.modflow6.packages.ims_complexity`.

    Returns
    -------
    dict
        Keywords of the IMS package. Theta and kappa are left out for another method than DBD, and
        nothing is given without Newton or with another preset.
    """
    if not options.newton or complexity != "COMPLEX":
        return {}
    dbd = options.under_relaxation in (None, "dbd")
    return {k: v for k, v in NEWTON_DAMPING.items() if dbd or k == "backtracking_number"}


def ims_options(options: Options) -> dict:
    """Give the settings of the linear solver the user wrote, in the case MODFLOW 6 writes.

    The preset gives the others.

    Parameters
    ----------
    options : Options
        Options of the solver, from `[solver]`.

    Returns
    -------
    dict
        Keywords of the IMS package, those left unset removed.
    """
    chosen = {
        "backtracking_number": options.backtracking_number,
        "linear_acceleration": options.linear_acceleration.upper()
        if options.linear_acceleration
        else None,
        "preconditioner_levels": options.preconditioner_levels,
        "preconditioner_drop_tolerance": options.preconditioner_drop_tolerance,
        "under_relaxation": options.under_relaxation.upper() if options.under_relaxation else None,
    }
    numbers = options.matrix_solver
    chosen |= {
        "under_relaxation_gamma": numbers.relaxation_gamma,
        "under_relaxation_theta": numbers.relaxation_theta,
        "under_relaxation_kappa": numbers.relaxation_kappa,
        "under_relaxation_momentum": numbers.relaxation_momentum,
        "backtracking_tolerance": numbers.backtracking_tolerance,
        "backtracking_reduction_factor": numbers.backtracking_reduction,
        "backtracking_residual_limit": numbers.backtracking_residual,
        "relaxation_factor": numbers.relaxation_factor,
        "number_orthogonalizations": numbers.orthogonalizations,
        "scaling_method": numbers.scaling_method.upper() if numbers.scaling_method else None,
        "ats_outer_maximum_fraction": options.time_steps.outer_fraction if options.ats else None,
    }
    if numbers.no_pseudo_transient is not None:
        chosen["no_ptcrecord"] = [numbers.no_pseudo_transient.upper()]
    if options.inner_rclose is not None:
        chosen["rcloserecord"] = [(options.inner_rclose, (numbers.closure_rule or "").upper())]
    if options.reordering_method != "none":
        chosen["reordering_method"] = options.reordering_method
    return {name: value for name, value in chosen.items() if value is not None}


# %% the mesh, and its raised top (DISV)


def disv_arguments(model: Model, equal_thickness: float) -> dict:
    """The arguments of the DISV package: the mesh, the layers and the active cells.

    `equal_thickness` is the key of the options, m.

    Parameters
    ----------
    model : Model
        Model of the run, with its mesh and column.
    equal_thickness : float
        Thickness difference under which a cell is not raised, in m, from `[solver]`.

    Returns
    -------
    dict
        Keyword arguments of the DISV package.
    """
    column = model.column
    nlay, n = column.botm.shape
    vertices, cell2d = disv_geometry(model)
    return {
        "nlay": nlay,
        "nvert": len(vertices),
        "vertices": vertices,
        "ncpl": n,
        "cell2d": cell2d,
        "top": computational_top(column.top, column.botm[0], raised_cells(model), equal_thickness),
        "botm": np.asarray(column.botm, dtype=float),
        "idomain": np.asarray(column.idomain, dtype=int),
        "length_units": "METERS",
    }


def disv_geometry(model: Model) -> tuple[list, list]:
    """The vertices and the cells of the mesh, as rows of the DISV package.

    The centre of a Voronoi cell is its seed, because the line between two seeds is
    perpendicular to their face. The centre of any other cell is the mean of its nodes.

    Parameters
    ----------
    model : Model
        Model of the run.

    Returns
    -------
    vertices : list
        Rows `[index, x, y]` of the vertices.
    cell2d : list
        Rows `[index, x, y, number of nodes, nodes]` of the cells.
    """
    grid = model.grid
    points = np.asarray(grid.vertices, dtype=float)
    cells = [oriented(cell, points) for cell in grid.cells]
    seeds = grid.engine == "voronoi"
    centres = grid.centres if seeds else [points[nodes].mean(axis=0) for nodes in cells]
    return (
        [[i, float(x), float(y)] for i, (x, y) in enumerate(points)],
        [
            [i, float(x), float(y), len(nodes), *nodes]
            for i, (nodes, (x, y)) in enumerate(zip(cells, centres, strict=True))
        ],
    )


def oriented(nodes: np.ndarray, vertices: np.ndarray) -> list[int]:
    """The nodes of a cell clockwise, as DISV wants them, without the -1 that pad the row.

    Parameters
    ----------
    nodes : np.ndarray
        Vertex indices of one cell, padded with -1. Set in
        `solvers.modflow6.packages.disv_geometry`.
    vertices : np.ndarray
        Coordinates (x, y) of the vertices of the mesh. From `Model.grid`.

    Returns
    -------
    list[int]
        Vertex indices of the cell, clockwise.
    """
    nodes = np.asarray(nodes, dtype=np.int64)
    nodes = nodes[nodes >= 0]
    x, y = vertices[nodes].T
    counterclockwise = np.dot(x, np.roll(y, -1)) > np.dot(y, np.roll(x, -1))
    return [int(nodes[0]), *nodes[:0:-1].tolist()] if counterclockwise else nodes.tolist()


def computational_top(
    ground: np.ndarray, bottom: np.ndarray, raised: np.ndarray, equal_thickness: float
) -> np.ndarray:
    """The top of the first layer given to MODFLOW 6, raised so that every cell is as thick, m.

    With Newton the transmissivity of a face is the saturated fraction of the upstream cell
    times the mean thickness of the two cells. On a slope where the thickness varies, this
    is not the water depth. With one thickness D for all, sat * D is exactly the water depth.
    The added volume is over the ground: it holds water only where a head goes over the ground,
    which the drains prevent where there are some. `vertical_conductivity` takes the added length
    back out of the vertical flow. A cell thinner by less than `equal_thickness` (m) stays as it is.

    Parameters
    ----------
    ground : np.ndarray
        Top of the first layer of each cell, (n,), in m. From `Model.column`.
    bottom : np.ndarray
        Bottom of the first layer of each cell, (n,), in m. From `Model.column`.
    raised : np.ndarray
        True on the cells whose top may be raised, from `solvers.modflow6.packages.raised_cells`.
    equal_thickness : float
        Thickness difference under which a cell stays as it is, in m.

    Returns
    -------
    np.ndarray
        Top given to MODFLOW 6, (n,), in m.
    """
    top = np.array(ground, dtype=float)
    if raised.any():
        thickness = ground[raised] - bottom[raised]
        missing = thickness.max() - thickness
        top[raised] += np.where(missing < equal_thickness, 0.0, missing)
    return top


def raised_cells(model: Model) -> np.ndarray:
    """The cells of the first layer whose top may be raised: active, and not under a lake.

    Parameters
    ----------
    model : Model
        Model of the run.

    Returns
    -------
    np.ndarray
        True on the active cells of the first layer that are not under a lake, (n,).
    """
    raised = columns.top_active_layer(model.column.idomain) == 0
    if model.descent is not None:
        raised &= np.asarray(model.descent.lake_of) < 0
    return raised


def raised_ratio(model: Model, equal_thickness: float) -> np.ndarray:
    """The thickness of each first cell under the computational top over its real one, (n,).

    Parameters
    ----------
    model : Model
        Model of the run.
    equal_thickness : float
        Thickness difference under which a cell is not raised, in m, from `[solver]`.

    Returns
    -------
    np.ndarray
        Computational thickness over real thickness of each first cell, (n,).
    """
    column, raised = model.column, raised_cells(model)
    ground, bottom = np.asarray(column.top, dtype=float), np.asarray(column.botm[0], dtype=float)
    top = computational_top(ground, bottom, raised, equal_thickness)
    ratio = np.ones(ground.size)
    ratio[raised] = (top - bottom)[raised] / (ground - bottom)[raised]
    return ratio


# %% conductivity and storage (NPF, STO)


def write_conductivity(gwf, model: Model, options: Options, xt3d: bool) -> None:
    """NPF: K in m/s, on layers that can all drain, and how the water crosses a face.

    Parameters
    ----------
    gwf : flopy.mf6.ModflowGwf
        Flow model that receives the package. Set in `solvers.modflow6.packages.assemble`.
    model : Model
        Model of the run.
    options : Options
        Options of the solver, from `[solver]`.
    xt3d : bool
        True when the flow takes the full gradient, from `solvers.modflow6.packages.xt3d_enabled`.
    """
    import flopy

    flopy.mf6.ModflowGwfnpf(
        gwf,
        icelltype=[1] * model.column.botm.shape[0],  # every layer can drain
        k=np.asarray(model.K, dtype=float),
        k33=vertical_conductivity(model, options.equal_thickness),
        **k_tensor_kwargs(model),
        **rewet_kwargs(model, options),
        **npf_switches(options, xt3d),
        save_specific_discharge=options.save_specific_discharge,
        save_saturation=options.save_saturation,
    )


def npf_switches(options: Options, xt3d: bool) -> dict:
    """The keywords of NPF that change how the flow between two cells is computed.

    Parameters
    ----------
    options : Options
        Options of the solver, from `[solver]`.
    xt3d : bool
        True when the flow takes the full gradient. From `solvers.modflow6.packages.xt3d_enabled`.

    Returns
    -------
    dict
        Keywords of NPF for the flow between two cells.
    """
    terms = options.flow_terms
    found = {"xt3doptions": ["XT3D"] if xt3d else None}
    if xt3d and options.full_gradient.right_hand_side:
        found["xt3doptions"] = ["XT3D", "RHS"]
    if terms.cell_averaging is not None:
        found["alternative_cell_averaging"] = terms.cell_averaging.upper()
    if terms.vertical_conductance is not None:
        dewatered = terms.vertical_conductance == "dewatered"
        found["cvoptions"] = ["VARIABLECV", "DEWATERED"] if dewatered else ["VARIABLECV"]
    if terms.perched:
        found["perched"] = True
    if terms.highest_saturation:
        found["highest_cell_saturation"] = True
    return found


def vertical_conductivity(model: Model, equal_thickness: float) -> np.ndarray:
    """The K33 written to NPF, (nlay, n) m/s: it cancels the raised top in the vertical flow.

    MODFLOW 6 takes the resistance between the centres of two layers from the thicknesses
    b1 and b2 of the grid it reads,

        A / C = b1 / (2 K33_1) + b2 / (2 K33_2).

    The computational top makes b1 longer than the real thickness of the first layer. K33_1
    times the ratio of the two thicknesses gives back the resistance of the real layer, with
    XT3D as with the standard conductance. A tilted tensor keeps its K33: XT3D also takes the
    lateral flow from it there, and no factor on K33 alone is right for both.

    Parameters
    ----------
    model : Model
        Model of the run.
    equal_thickness : float
        Thickness difference under which a cell is not raised, in m, from `[solver]`.

    Returns
    -------
    np.ndarray
        K33 written to NPF, (nlay, n), in m/s.
    """
    k33 = k33_of(np.asarray(model.K, dtype=float), model.K33, model.K_over_Kv)
    if k33.shape[0] == 1 or tensor_is_tilted(model):
        return k33
    k33 = np.array(k33, dtype=float)
    k33[0] *= raised_ratio(model, equal_thickness)
    return k33


def k_tensor_kwargs(model: Model) -> dict[str, np.ndarray]:
    """K22 and the angles of the conductivity tensor, when the model has them.

    Parameters
    ----------
    model : Model
        Model of the run.

    Returns
    -------
    dict[str, np.ndarray]
        K22 and the angles of the conductivity tensor the Model has, as keywords of NPF.
    """
    kw = out.tensor_angles(model)
    if model.K22 is not None:
        kw["k22"] = np.asarray(model.K22, dtype=float)
    return kw


def rewet_kwargs(model: Model, options: Options) -> dict:
    """The rewetting of dry cells, for the scheme without Newton.

    Parameters
    ----------
    model : Model
        Model of the run.
    options : Options
        Options of the solver, from `[solver]`.

    Returns
    -------
    dict
        Rewetting keywords of NPF, empty without `rewet`.

    Raises
    ------
    SolverError
        When `rewet` is asked with Newton (E405).
    """
    if not options.rewet:
        return {}
    if options.newton:
        raise SolverError(
            "Newton already lets a dry cell rewet, set newton = false to use rewet",
            code="E405",
        )
    record = ["WETFCT", options.rewet_wetfct, "IWETIT", options.rewet_iwetit]
    record += ["IHDWET", options.rewet_ihdwet]
    active = np.asarray(model.column.idomain) > 0
    return {"rewet_record": record, "wetdry": np.where(active, options.rewet_wetdry, 0.0)}


def xt3d_enabled(model: Model, options: Options) -> bool:
    """Whether the flow between two cells takes the full gradient (XT3D).

    The option of the user wins. Else it is on for a K tensor that needs it, for triangles,
    and for a mesh whose lines between centres cross the faces far from the right angle.

    Parameters
    ----------
    model : Model
        Model of the run.
    options : Options
        Options of the solver, from `[solver]`.

    Returns
    -------
    bool
        True when the flow between two cells takes the full gradient.
    """
    if options.xt3d is not None:
        return options.xt3d
    if tensor_needs_xt3d(model, options.full_gradient):
        return True
    if model.grid.shape is not None:
        return False
    if model.grid.engine == "triangle":
        return True
    return too_skewed(model.grid, options.full_gradient)


def may_cycle(model: Model, options: Options) -> bool:
    """Whether the run takes the full gradient with Newton on triangles, which may not converge.

    The cross terms of XT3D stay at equal heads, while Newton scales the face by its saturation, so
    the equations of a nearly dry cell may have no solution.

    Parameters
    ----------
    model : Model
        Model of the run.
    options : Options
        Options of the solver, from `[solver]`.

    Returns
    -------
    bool
        True for these three together.
    """
    return options.newton and model.grid.engine == "triangle" and xt3d_enabled(model, options)


def too_skewed(grid: Grid, rule: FullGradient) -> bool:
    """Whether more faces than `skew_share` are crossed at more than `skew_angle` from their normal.

    The flux between two centres is then no longer consistent. The quantile of the angles says the
    same as the share, up to the interpolation between two faces of a small mesh.

    Parameters
    ----------
    grid : Grid
        Mesh whose faces and cell centres give the angles. From `Model.grid`.
    rule : FullGradient
        Thresholds of the skewness, from `[solver.full_gradient]`.

    Returns
    -------
    bool
        True when more faces than `skew_share` are crossed at more than `skew_angle` from their
        normal.
    """
    geo = geometry(grid)
    between = (geo.edge_cells[:, 1] >= 0) & (geo.edge_length > 0.0)
    vertices = np.asarray(grid.vertices, dtype=float)[:, :2]
    angles = edge_nonorthogonality(grid.centres, vertices, geo, between)
    angles = angles[~np.isnan(angles)]
    if angles.size == 0:
        return False
    return bool(
        np.mean(angles > rule.skew_angle) > rule.skew_share
        or np.percentile(angles, 100.0 * (1.0 - rule.skew_share)) > rule.skew_angle
    )


def tensor_needs_xt3d(model: Model, rule: FullGradient) -> bool:
    """Whether the K tensor is tilted, or anisotropic off the faces of the cells.

    MODFLOW 6 reads angle2 and angle3 only under XT3D, and the flux between two cells drops
    the cross terms of a tensor turned in the plane.

    Parameters
    ----------
    model : Model
        Model of the run.
    rule : FullGradient
        Tolerances of the anisotropy, from `[solver.full_gradient]`.

    Returns
    -------
    bool
        True when the K tensor is tilted, or anisotropic off the faces of the cells.
    """
    if tensor_is_tilted(model):
        return True
    angles = model.angles or {}
    rows_and_columns = model.grid.shape is not None
    if model.K22 is not None:
        anisotropic = ~np.isclose(model.K22, model.K, rtol=rule.anisotropy_tolerance, atol=0.0)
        if rows_and_columns:
            turned = np.remainder(angles.get("angle1", 0.0), 90.0)
            anisotropic &= np.minimum(turned, 90.0 - turned) > rule.axis_tolerance
        return bool(anisotropic.any())
    return False


def tensor_is_tilted(model: Model) -> bool:
    """Whether a main axis of the K tensor leaves the horizontal (angle2 or angle3).

    Parameters
    ----------
    model : Model
        Model of the run.

    Returns
    -------
    bool
        True when angle2 or angle3 is not zero somewhere.
    """
    angles = model.angles or {}
    return any(np.any(angles[name] != 0.0) for name in ("angle2", "angle3") if name in angles)


def warn_of_a_wrong_tensor(model: Model, options: Options, xt3d: bool) -> None:
    """Warn of the two cases where MODFLOW 6 gives a K tensor a flow that is off.

    Parameters
    ----------
    model : Model
        Model of the run.
    options : Options
        Options of the solver, from `[solver]`.
    xt3d : bool
        True when the flow takes the full gradient. From `solvers.modflow6.packages.xt3d_enabled`.
    """
    if not xt3d and tensor_needs_xt3d(model, options.full_gradient):
        warn(
            "xt3d = false with a K tensor that is tilted or off the cell faces: the "
            "heads are off by a share of the drawdown that refinement does not reduce, remove "
            "the option",
            stacklevel=3,
        )
    ratio = raised_ratio(model, options.equal_thickness).max()
    if tensor_is_tilted(model) and model.column.botm.shape[0] > 1 and ratio > 1.0:
        warn(
            "the K tensor is tilted and the thickness of the first layer varies: MODFLOW 6 reads "
            f"this layer up to {ratio:.2g} times too thick, so the vertical head differences are "
            "too large (at 20 degrees, 8 % of the head rise for a ratio of 3 and 20 % for 7); give "
            "the first layer one thickness",
            stacklevel=3,
        )


def write_storage(gwf, model: Model, options: Options) -> None:
    """STO: Ss in 1/m under the water table, Sy at the water table, none in a steady period.

    Parameters
    ----------
    gwf : flopy.mf6.ModflowGwf
        Flow model that receives the package. Set in `solvers.modflow6.packages.assemble`.
    model : Model
        Model of the run.
    options : Options
        Options of the solver, from `[solver]`.
    """
    import flopy

    steady = np.asarray(model.time.steady, dtype=bool)
    changes = changing_periods(steady[:, None])
    flopy.mf6.ModflowGwfsto(
        gwf,
        sy=np.asarray(model.Sy, dtype=float),
        ss=np.asarray(model.Ss, dtype=float),
        iconvert=[1] * model.column.botm.shape[0],
        ss_confined_only=options.flow_terms.confined_storage or None,
        steady_state={kper: True for kper in changes if steady[kper]},
        transient={kper: True for kper in changes if not steady[kper]},
    )


# %% recharge and evaporation (RCHA, EVTA)


def write_recharge(gwf, model: Model, options: Options) -> None:
    """RCHA: the recharge of each cell, m/s.

    Parameters
    ----------
    gwf : flopy.mf6.ModflowGwf
        Flow model that receives the package. Set in `solvers.modflow6.packages.assemble`.
    model : Model
        Model of the run.
    options : Options
        Options of the solver, from `[solver]`.
    """
    import flopy

    flopy.mf6.ModflowGwfrcha(
        gwf,
        recharge={0: 0.0} if model.recharge is None else areal_rates(model.recharge),
        pname="RCHA",
        fixed_cell=options.flow_terms.fixed_cell or None,
        irch=recharged_layer(model.column.idomain),
    )


def write_evaporation(gwf, model: Model, options: Options) -> None:
    """EVTA: the uptake falls linearly from its rate at the surface to zero at `depth`.

    Parameters
    ----------
    gwf : flopy.mf6.ModflowGwf
        Flow model that receives the package. Set in `solvers.modflow6.packages.assemble`.
    model : Model
        Model of the run.
    options : Options
        Options of the solver, from `[solver]`.
    """
    import flopy

    evaporation = model.evaporation
    if evaporation is None:
        return
    flopy.mf6.ModflowGwfevta(
        gwf,
        surface=np.asarray(evaporation.surface, dtype=float),
        depth=float(evaporation.depth),
        rate=areal_rates(evaporation.rate),
        pname="EVTA",
        fixed_cell=options.flow_terms.fixed_cell or None,
        ievt=recharged_layer(model.column.idomain),
    )


def areal_rates(rates: np.ndarray) -> dict[int, float | np.ndarray]:
    """A rate per cell (nper, n) in m/s by period, one number when it is the same everywhere.

    Parameters
    ----------
    rates : np.ndarray
        Rate of each period and cell, (nper, n), in m/s. From `Model.evaporation` or
        `Model.recharge`.

    Returns
    -------
    dict[int, float | np.ndarray]
        Rates by period, one number when uniform, for the first period and each one that changes.
    """
    rates = np.asarray(rates, dtype=float)
    return {
        kper: float(rates[kper, 0]) if np.ptp(rates[kper]) == 0.0 else rates[kper]
        for kper in changing_periods(rates)
    }


def changing_periods(series: np.ndarray) -> list[int]:
    """The first period, and each period whose values differ from the period before.

    MODFLOW 6 keeps the last values it read, so the other periods are not written.

    Parameters
    ----------
    series : np.ndarray
        Values with one row per period.

    Returns
    -------
    list[int]
        Index 0 and each period whose values differ from the period before.
    """
    series = np.atleast_2d(series)
    return [0, *(1 + np.flatnonzero((series[1:] != series[:-1]).any(axis=1))).tolist()]


def recharged_layer(idomain: np.ndarray) -> np.ndarray | None:
    """The layer that takes the recharge of each column, None to let MODFLOW 6 find it.

    MODFLOW 6 looks under the inactive cells by itself, but it stops on a pass-through cell (idomain < 0,
    a layer of zero thickness), which holds no water.

    Parameters
    ----------
    idomain : np.ndarray
        Activity of each cell of each layer, negative for a pass-through cell. From
        `Column.idomain`.

    Returns
    -------
    np.ndarray | None
        Layer that takes the recharge of each column, None to let MODFLOW 6 find it.
    """
    if not (np.asarray(idomain) < 0).any():
        return None
    return np.maximum(columns.top_active_layer(idomain), 0)


# %% fixed heads, general heads and drains (CHD, GHB, DRN)


def write_fixed_heads(gwf, model: Model, rows: list[FixedHead]) -> None:
    """CHD: one head per cell and period, m. `merge_fixed_heads` says who wins on a shared cell.

    Parameters
    ----------
    gwf : flopy.mf6.ModflowGwf
        Flow model that receives the package.
    model : Model
        Model of the run.
    rows : list[FixedHead]
        Fixed-head boundaries of the Model.
    """
    import flopy

    merged = merge_fixed_heads(tuple(rows), int(model.time.ends.size))
    if merged is None or merged.layers.size == 0:
        return
    where = list(zip(merged.layers.tolist(), merged.cells.tolist(), strict=True))
    flopy.mf6.ModflowGwfchd(
        gwf,
        stress_period_data={
            kper: [[*cell, h] for cell, h in zip(where, merged.head[kper].tolist(), strict=True)]
            for kper in changing_periods(merged.head)
        },
    )


def write_general_heads(gwf, model: Model, rows: list[GeneralHead]) -> None:
    """GHB: inflow = conductance * (head of the water body - head of the cell), m3/s.

    Parameters
    ----------
    gwf : flopy.mf6.ModflowGwf
        Flow model that receives the package.
    model : Model
        Model of the run.
    rows : list[GeneralHead]
        General heads of the Model.
    """
    import flopy

    where = [(int(k), int(c)) for row in rows for k, c in zip(row.layers, row.cells, strict=True)]
    if not where:
        return
    head = np.concatenate([row.head for row in rows], axis=1)
    conductance = np.concatenate([row.conductance for row in rows]).tolist()
    data = {
        kper: [
            [*cell, h, c]
            for cell, h, c in zip(where, head[kper].tolist(), conductance, strict=True)
        ]
        for kper in changing_periods(head)
    }
    flopy.mf6.ModflowGwfghb(gwf, pname="GHB", stress_period_data=data)


def write_drains(gwf, model: Model, rows: list[Drain], depth: float | None = None) -> None:
    """DRN: outflow = conductance * (head - elevation) while the head is above, m3/s.

    `mover` lets the drained water go to a lake or a reach. With a `depth` in m the
    conductance grows with the head over it.

    Parameters
    ----------
    gwf : flopy.mf6.ModflowGwf
        Flow model that receives the package.
    model : Model
        Model of the run.
    rows : list[Drain]
        Drain boundaries of the Model.
    depth : float | None, optional
        Head above a drain over which its conductance grows, in m, None for a drain open or closed,
        from `[solver.flow_terms]`.
    """
    import flopy

    moved = any(transfer.from_kind == "drain" for transfer in model.transfers)
    flopy.mf6.ModflowGwfdrn(
        gwf,
        pname="DRN",
        stress_period_data=drain_period_data(model, rows, depth),
        mover=True if moved else None,
        **({} if depth is None else DRAIN_DEPTH_COLUMN),
    )


def drain_period_data(model: Model, rows: list[Drain], depth: float | None) -> dict[int, list]:
    """The DRN rows of each period: layer, cell, elevation, conductance, and `depth` when it is set.

    Every row of the Model is written, in its order: a mover names a drain by its row.

    Parameters
    ----------
    model : Model
        Model of the run.
    rows : list[Drain]
        Drain boundaries of the Model.
    depth : float | None
        Drain depth added to each row, in m, None without it.

    Returns
    -------
    dict[int, list]
        DRN rows by period: layer, cell, elevation, conductance, and `depth` when set.
    """
    periods = {id(d): np.array([0]) if d.periods is None else np.asarray(d.periods) for d in rows}
    more = [] if depth is None else [float(depth)]
    data = {}
    for kper in np.unique(np.concatenate(list(periods.values()))).tolist():
        data[kper] = []
        for drain in rows:
            known = np.searchsorted(periods[id(drain)], kper, side="right") - 1
            conductance = np.atleast_2d(drain.conductance)[known]
            data[kper] += [
                [int(layer), int(cell), float(elevation), float(c), *more]
                for layer, cell, elevation, c in zip(
                    drain.layers, drain.cells, drain.elevation, conductance, strict=True
                )
            ]
    return data


DRAIN_DEPTH_COLUMN = {"auxiliary": ["drain_depth"], "auxdepthname": "drain_depth"}
"""The name DRN gives to the column of its rows that holds `drain_depth`."""

BOUNDARY_PACKAGES = {
    FixedHead: write_fixed_heads,
    GeneralHead: write_general_heads,
    Drain: write_drains,
}
"""Class of a boundary of the Model -> the function `(gwf, model, rows)` that writes its package."""

# %% wells and walls (WEL, HFB)


def write_wells(gwf, model: Model, options: Options, top: np.ndarray) -> None:
    """WEL: a rate per well and period, m3/s, negative when it pumps.

    Parameters
    ----------
    gwf : flopy.mf6.ModflowGwf
        Flow model that receives the package. Set in `solvers.modflow6.packages.assemble`.
    model : Model
        Model of the run.
    options : Options
        Options of the solver, from `[solver]`.
    top : np.ndarray
        Computational top of the first layer, (n,), in m, from
        `solvers.modflow6.packages.computational_top`.
    """
    import flopy

    wells = model.wells
    if not wells:
        return
    rates = np.array([well.rate for well in wells], dtype=float).T
    where = [[int(well.layer), int(well.cell)] for well in wells]
    column = model.column
    height = options.well_reduction_length
    flopy.mf6.ModflowGwfwel(
        gwf,
        stress_period_data={
            kper: [[*cell, float(q)] for cell, q in zip(where, rates[kper], strict=True)]
            for kper in changing_periods(rates)
        },
        flow_reduction_length=True if height is not None else None,
        auto_flow_reduce=height
        if height is not None
        else (
            well_flow_reduce_fraction(
                wells, column.top, top, column.botm[0], options.well_reduction
            )
            if options.newton
            else None
        ),
    )


def well_flow_reduce_fraction(
    wells, ground: np.ndarray, top: np.ndarray, bottom: np.ndarray, share: float
) -> float:
    """The AUTO_FLOW_REDUCE that starts at a `share` of the real thickness of the first layer.

    MODFLOW 6 counts the fraction on the raised top. There is one value for all the wells, so
    the most raised cell gives it.

    Parameters
    ----------
    wells : Sequence[Well]
        Wells of the Model. From `Model.wells`.
    ground : np.ndarray
        Real top of the first layer, (n,), in m. From `Model.column`.
    top : np.ndarray
        Computational top of the first layer, (n,), in m. From
        `solvers.modflow6.packages.disv_arguments`.
    bottom : np.ndarray
        Bottom of the first layer, (n,), in m. From `Model.column`.
    share : float
        Share of the real thickness under which pumping is reduced, `well_reduction` of `[solver]`.

    Returns
    -------
    float
        Value of AUTO_FLOW_REDUCE, the share counted on the raised top of the most raised well cell.
    """
    cells = [int(well.cell) for well in wells if int(well.layer) == 0]
    real = (ground[cells] - bottom[cells]) / (top[cells] - bottom[cells])
    return share * float(np.min(real, initial=1.0))


def write_barriers(gwf, model: Model) -> None:
    """HFB: the conductance per unit area `hydchr` (1/s) of each face a wall crosses.

    Parameters
    ----------
    gwf : flopy.mf6.ModflowGwf
        Flow model that receives the package. Set in `solvers.modflow6.packages.assemble`.
    model : Model
        Model of the run.
    """
    import flopy

    rows = [
        [(int(layer), int(a)), (int(layer), int(b)), float(hydchr)]
        for wall in model.barriers
        for a, b, layer, hydchr in zip(
            wall.cell_a, wall.cell_b, wall.layer, wall.hydchr, strict=True
        )
    ]
    if rows:
        flopy.mf6.ModflowGwfhfb(gwf, pname="HFB", maxhfb=len(rows), stress_period_data={0: rows})


# %% the water moved from one package to another (MVR)


TRANSFER_PACKAGE = {"lake": "LAK", "reach": "SFR", "drain": "DRN"}
"""Kind of a transfer of the Model -> the package that holds it."""


def write_transfers(gwf, model: Model) -> None:
    """MVR: a share of the water that leaves a drain, a lake outlet or a reach goes to another one.

    It comes last, because it names packages that must already exist. The rows of period 0 are
    `[pname1, id1, pname2, id2, mvrtype, value]`, with ids from 0.

    Parameters
    ----------
    gwf : flopy.mf6.ModflowGwf
        Flow model that receives the package. Set in `solvers.modflow6.packages.assemble`.
    model : Model
        Model of the run.
    """
    import flopy

    if not model.transfers:
        return
    rows = [
        [
            TRANSFER_PACKAGE[t.from_kind],
            int(t.from_id),
            TRANSFER_PACKAGE[t.to_kind],
            int(t.to_id),
            str(t.rule).strip().upper(),
            float(t.value),
        ]
        for t in model.transfers
    ]
    packages = sorted({(str(row[0]),) for row in rows} | {(str(row[2]),) for row in rows})
    flopy.mf6.ModflowGwfmvr(
        gwf,
        pname="MVR",
        maxmvr=len(rows),
        maxpackages=len(packages),
        packages=packages,
        perioddata={0: rows},
    )


# %% the whole simulation


def assemble(
    model: Model, options: Options, call: Call, folder: Path, name: str, heads_only: bool = False
) -> Sim:
    """The flopy simulation of a Model, in memory. `heads_only` saves the heads and no flow.

    The packages are written in the order of the list at the head of the file. The Sim keeps in
    `sim.native` what the other functions need:

    - `name`, `sim_name`: the name of the run, and its form of 16 characters that MODFLOW 6 takes
    - `flopy`, `gwf`, `ic`: the flopy simulation, its flow model and its initial condition
    - `lakes`, `streams`: what `write_lakes` and `write_streams` noted of the observations, or None
    - `written`: whether the input files are on the disk
    - `cyclic_spinup`: `settled`, `cycles` and `max_head_diff_m`, when a cyclic start ran
    - after `run`, `heads` (T, nlay, n) in m, `times` (T,) in s, `stamps` the (kstp, kper) of each
      from 0, and `means` the `PeriodMeans` of the flows (`results.mean_of` opens one)
    - `spent`: True once a `rerun` took the flopy objects, see there

    Parameters
    ----------
    model : Model
        Model of the run.
    options : Options
        Options of the solver, from `[solver]`.
    call : Call
        Bounds and observers of the run.
    folder : Path
        Folder of the simulation, made when missing.
    name : str
        Name of the run, used in the file names.
    heads_only : bool, optional
        True to save the heads and no flow.

    Returns
    -------
    Sim
        Run with its flopy simulation in memory, not written yet.

    Raises
    ------
    SolverError
        When K is missing, the mesh is `catchment`, or an option cannot serve this model.
    """
    import flopy
    from flopy.mf6.data.mfstructure import MFStructure

    if model.K is None or not np.all(np.isfinite(model.K)):
        raise SolverError(
            'modflow6 reads K on every cell, set [model.K], or write mode = "prepare" in [run]',
            code="E405",
        )
    if model.grid.engine == "catchment":
        raise SolverError(
            "modflow6 needs a mesh of several cells, not catchment; use linear_reservoir",
            code="E407",
        )
    sim_name = safe_name(name)
    if options.runner == "subprocess" and lake_rules(model):
        raise SolverError(
            "exposed_band_runoff, a gate or a drowned weir follows the stage of the lake at each "
            'step, which the mf6 program cannot do; use runner = "api" or leave them out',
            code="E407",
        )
    if model.lakes and model.time is not None and np.any(model.time.steady):
        for lake in model.lakes:
            if not lake.steady_hold and any(o.gate is not None for o in lake.outlets):
                raise SolverError(
                    f"model.lakes.{lake.id}: a gate cannot be solved in a steady period, where the "
                    "stage is not known before; set steady_stage_hold = true",
                    code="E405",
                )
    if options.lak_implicit and model.lakes:
        refuse_implicit_lakes(model, options)
    folder.mkdir(parents=True, exist_ok=True)
    with STRUCTURE_LOCK:
        MFStructure()
    sim = flopy.mf6.MFSimulation(
        sim_name=sim_name,
        sim_ws=str(folder),
        exe_name=str(bin_dir() / binary_name("mf6")),
        profile_option="DETAIL" if options.profile else None,
    )
    write_all_digits(sim)

    write_time(sim, model, options)
    xt3d = xt3d_enabled(model, options)
    if xt3d and (named := terms_against_xt3d(options)):
        raise SolverError(
            f"this mesh or this K tensor needs the full gradient (XT3D), which has no "
            f"{named[0]}; remove [solver.flow_terms] {named[0]} or set xt3d = false",
            code="E405",
        )
    warn_of_a_wrong_tensor(model, options, xt3d)
    ims = write_matrix_solver(sim, options, sim_name, xt3d)
    newton = ["NEWTON", "UNDER_RELAXATION"] if options.newton_under_relaxation else ["NEWTON"]
    gwf = flopy.mf6.ModflowGwf(
        sim,
        modelname=sim_name,
        save_flows=True,
        print_input=False,
        print_flows=False,
        newtonoptions=newton if options.newton else None,
    )
    sim.register_ims_package(ims, [gwf.name])

    mesh = disv_arguments(model, options.equal_thickness)
    flopy.mf6.ModflowGwfdisv(gwf, **mesh)
    ic = flopy.mf6.ModflowGwfic(gwf, strt=start_head(model))
    write_conductivity(gwf, model, options, xt3d)
    write_storage(gwf, model, options)
    write_recharge(gwf, model, options)
    write_evaporation(gwf, model, options)
    for boundary, writer in BOUNDARY_PACKAGES.items():
        if rows := [b for b in model.boundaries if isinstance(b, boundary)]:
            depth = {"depth": options.flow_terms.drain_depth} if boundary is Drain else {}
            writer(gwf, model, rows, **depth)
    write_wells(gwf, model, options, mesh["top"])
    write_barriers(gwf, model)
    lakes = write_lakes(gwf, model, name, options)
    streams = write_streams(gwf, model, name, options)
    write_transfers(gwf, model)
    write_outputs(gwf, options, name, heads_only)
    native = {
        "name": name,
        "sim_name": sim_name,
        "flopy": sim,
        "gwf": gwf,
        "ic": ic,
        "lakes": lakes,
        "streams": streams,
        "written": False,
    }
    return Sim(model, options, call, solver="modflow6", native=native, folder=folder)


def write_outputs(gwf, options: Options, name: str, heads_only: bool) -> None:
    """Write OC, the heads of the last step of each period, or of every step.

    libmf6 hands the flows over in memory, so only the mf6 program writes them.

    Parameters
    ----------
    gwf : flopy.mf6.ModflowGwf
        Flow model that receives the package. Set in `solvers.modflow6.packages.assemble`.
    options : Options
        Options of the solver, from `[solver]`.
    name : str
        Name of the run, used in the file names.
    heads_only : bool
        True to save only the last head of each period and no budget.
    """
    import flopy

    save = [("HEAD", "ALL" if options.every_step and not heads_only else "LAST")]
    if options.runner == "subprocess" and not heads_only:
        save.append(("BUDGET", "ALL"))
    flopy.mf6.ModflowGwfoc(
        gwf,
        head_filerecord=f"{name}.hds",
        budget_filerecord=f"{name}.cbc" if len(save) > 1 else None,
        saverecord=save,
        printrecord=[("BUDGET", "ALL")],
    )


def start_head(model: Model) -> np.ndarray:
    """The head the run starts from, (nlay, n) m.

    Parameters
    ----------
    model : Model
        Model of the run, with its initial rule or state.

    Returns
    -------
    np.ndarray
        Head the run starts from, (nlay, n), in m.
    """
    initial, column = model.initial, model.column
    if isinstance(initial, SolvedState):
        return np.asarray(initial.head, dtype=float).reshape(column.botm.shape)
    if isinstance(initial, PriorState):
        return restart_heads(initial.head, top=column.top, shape=column.botm.shape)
    return start_heads(initial, column.top, column.botm)


def refuse_implicit_lakes(model: Model, options: Options) -> None:
    """Refuse what MODFLOW 6 cannot solve with the option IMPLICIT of its LAK package.

    The matrix is not symmetric, so the conjugate gradient (CG) does not apply, and a lake
    without a connection to the aquifer has no equation.

    Parameters
    ----------
    model : Model
        Model of the run, with lakes.
    options : Options
        Options of the solver, from `[solver]`.

    Raises
    ------
    SolverError
        When the linear solver is CG or a lake has no connection to the aquifer (E405).
    """
    cg = ims_complexity(options, xt3d=xt3d_enabled(model, options)) == "SIMPLE"
    if options.linear_acceleration == "cg" or (options.linear_acceleration is None and cg):
        raise SolverError(
            'lak_implicit makes the matrix asymmetric, set linear_acceleration = "bicgstab"',
            code="E405",
        )
    if alone := [lake.id for lake in model.lakes if lake.conn_cell.size == 0]:
        raise SolverError(
            f"lak_implicit needs a connection to the aquifer, lake {alone[0]} has none; "
            "remove lak_implicit",
            code="E405",
        )


def safe_name(name: str, max_len: int = 16) -> str:
    """Sanitize a MODFLOW 6 model name to lowercase <= `max_len` chars with a stable hash.

    Parameters
    ----------
    name : str
        Name to make safe.
    max_len : int, optional
        Most characters of the result.

    Returns
    -------
    str
        Lower case name without spaces, cut and hashed when too long.
    """
    text = re.sub(r"\s+", "_", str(name).strip()).lower()
    if len(text) <= max_len:
        return text
    if max_len <= 6:
        return text[:max_len]
    digest = hashlib.sha1(str(name).encode("utf-8")).hexdigest()[:6]
    return f"{text[: max_len - 7]}_{digest}"


def write_all_digits(sim) -> None:
    """Make flopy write the numbers of a simulation without rounding them.

    Parameters
    ----------
    sim : flopy.mf6.MFSimulation
        Simulation whose numbers are written without rounding. Set in
        `solvers.modflow6.coupled_transport.followed` or `solvers.modflow6.packages.assemble`.
    """
    sim.simulation_data.float_precision = FLOAT_DECIMALS
    sim.simulation_data.float_characters = FLOAT_WIDTH


def write(sim: Sim) -> None:
    """Write the input files of MODFLOW 6 in the folder of the simulation.

    Parameters
    ----------
    sim : Sim
        Built run, with its flopy simulation in `native`.
    """
    refuse_long_paths(sim.native["flopy"])
    sim.native["flopy"].write_simulation(silent=True)
    sim.native["written"] = True


def refuse_long_paths(sim, *, windows: bool = os.name == "nt") -> None:
    """Refuse a path the Fortran runtime of Windows cannot open.

    Parameters
    ----------
    sim : flopy.mf6.MFSimulation
        Simulation to check. From `Sim.native` or `solvers.modflow6.coupled_transport.followed`.
    windows : bool, optional
        True to apply the path limit of Windows.

    Raises
    ------
    SolverError
        When a path is longer than Windows opens (E406).
    """
    longest = max(workspace_paths(sim), key=len)
    if windows and len(longest) > WINDOWS_PATH_LIMIT:
        raise SolverError(
            f"the path {longest} has {len(longest)} characters and Windows opens "
            f"{WINDOWS_PATH_LIMIT}, move the project to a shorter folder",
            code="E406",
        )


def workspace_paths(sim) -> list[str]:
    """Every file MODFLOW 6 opens for a flopy simulation, inputs and outputs.

    Parameters
    ----------
    sim : flopy.mf6.MFSimulation
        Simulation to list. From `Sim.native` or `solvers.modflow6.coupled_transport.followed`.

    Returns
    -------
    list[str]
        Path of every input and output file MODFLOW 6 opens.
    """
    folder = Path(sim.simulation_data.mfpath.get_sim_path()).absolute()
    names = ["mfsim.nam", "mfsim.lst"]
    packages = list(sim.sim_package_list)
    for model in (sim.get_model(name) for name in sim.model_names):
        namefile = model.name_file.filename
        names += [namefile, str(Path(namefile).with_suffix(".lst"))]
        packages += model.packagelist
    for package in packages:
        names += [package.filename, f"{package.filename}.grb"]
        for block in package.blocks.values():
            for option, dataset in block.datasets.items():
                if option.endswith("filerecord") or option == "continuous":
                    rows = dataset.get_data()
                    names += [str(row if option == "continuous" else row[0]) for row in rows or ()]
    return [str(folder / name) for name in names]
