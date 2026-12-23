"""Solute and particles in a uniform flow of pore velocity v = q / n: front, decay, straight paths.

1. A front in a column. The recharge of the west cells carries the whole flow of the column at the
concentration c0, so the inlet is a flux: v c - D dc/dx = v c0 at x = 0. In a semi-infinite column
that starts clean, the resident concentration of dc/dt = D d2c/dx2 - v dc/dx is

    c / c0 = erfc((x - v t) / r) / 2 + sqrt(v^2 t / (pi D)) exp(-(x - v t)^2 / r^2)
             - (1 + v x / D + v^2 t / D) exp(v x / D) erfc((x + v t) / r) / 2,    r = 2 sqrt(D t),

(Lapidus and Amundson, 1952; solution A2 of van Genuchten and Alves, 1982). The column of Ogata and
Banks (1961) has the same equation under a held concentration, an inlet HydroModPy does not have.
An implicit step dt adds a dispersion v^2 dt / 2, so the error falls with the time step.

2. A first-order decay in a closed cell at rest: c(t) = c0 exp(-k t). An implicit step gives
c_n = c0 (1 + k dt)^-n, checked to the closure of the solver.

3. Particles in a uniform flow q that crosses the mesh at 20 degrees: they go straight at the
velocity q / n, and the method of Pollock (1988) is exact. The head is held at its exact value on
every cell of the rim, and a particle is followed until it enters one: there the exchange with the
outside is part of the flow of the faces. When the flow runs exactly along the edges of the mesh, the
PRT of MODFLOW 6 (6.6.3 and 6.8.2) moves some particles up to 2.5 times too far on triangles and
Voronoi cells, with exact heads. At 0.01 degree the error is already under 0.2 %.

All values are SI (m, s, m/s, kg/m3).
"""

from __future__ import annotations

import dataclasses

import numpy as np

from hydromodpy.grid import locate
from hydromodpy.model import Model
from hydromodpy.model.initial import HeadRule
from hydromodpy.solvers.modflow6 import particles as mf6_prt
from hydromodpy.solvers.modflow6 import solute as mf6_gwt
from hydromodpy.solvers.modflow_nwt import particles as modpath
from hydromodpy.solvers.modflow_nwt import solute as mt3dms
from validation_cases.cases.patch_test_skewed_triangles import skewed_grid
from validation_cases.grid import Case, Comparison, Played
from validation_cases.measures import largest, rms
from validation_cases.meshes import boundary_sides, box_grid
from validation_cases.models import fixed_head, one_layer_model, stepped_time

DAY_S = 86400.0
LABEL, FIELD = "NO3", "concentration_no3"

# the front
COLUMN_M, COLUMN_CELL_M = 20.0, 0.1  # the front stands at 10 m at the end, 14 m counting its spread
VELOCITY_M_S, DISPERSION_M2_S = 0.1 / DAY_S, 0.01 / DAY_S
COLUMN_POROSITY, COLUMN_TOP_M, COLUMN_K_M_S = 0.3, 10.0, 10.0 / DAY_S
COLUMN_HEAD_M = 20.0  # above the top: the cells stay full and v uniform
FRONT_PERIOD_S, FRONT_NPER, FRONT_NSTP = 5.0 * DAY_S, 20, 20  # steps of 0.25 day at h
PROBE_X_M, PROBE_PERIODS = (1.0, 5.0, 10.0), (4, 12, 20)  # at 20, 60 and 100 days
SEEN = 1.0e-3  # a probe counts where the exact concentration is over this share of c0

# the decay
DECAY_1_S, DECAY_PERIOD_S, DECAY_NPER, DECAY_NSTP = 1.0e-6, 5.0e4, 20, 10

# the particles
STRIP_M, STRIP_WIDTH_M, STRIP_CELL_M = 100.0, 40.0, 10.0
STRIP_TOP_M, STRIP_K_M_S, STRIP_POROSITY = 10.0, 1.0e-4, 0.25
ORIGIN_HEAD_M, GRADIENT = 21.0, 0.01  # over the top everywhere, so the thickness is constant
FLOW_ANGLE_RAD = np.radians(20.0)  # from the x axis
TRACK_PERIOD_S, TRACK_NPER = 10.0 * DAY_S, 10


def front_exact(x: np.ndarray, t: float) -> np.ndarray:
    """The resident concentration [c / c0] of the flux inlet at the abscissae x [m] and the time t [s]."""
    from scipy.special import erfc, log_ndtr

    v, d = VELOCITY_M_S, DISPERSION_M2_S
    width = 2.0 * np.sqrt(d * t)
    # exp(v x / D) erfc(z) / 2 through its logarithm: the first factor alone overflows
    tail = np.exp(v * x / d + log_ndtr(-np.sqrt(2.0) * (x + v * t) / width))
    return (
        0.5 * erfc((x - v * t) / width)
        + np.sqrt(v * v * t / (np.pi * d)) * np.exp(-(((x - v * t) / width) ** 2))
        - (1.0 + v * x / d + v * v * t / d) * tail
    )


def build_front(h: float, mesh: str) -> Model:
    """A column of squares one row wide, of three rows otherwise; the west recharge is its whole flow.

    On one row every triangle touches a side, and the XT3D dispersion of MODFLOW 6 is unstable.
    """
    width = h if mesh == "regular" else 3.0 * h
    grid = box_grid(mesh, COLUMN_M, width, h)
    sides = boundary_sides(grid)
    west = sides["west"]
    flow_m3_s = VELOCITY_M_S * COLUMN_POROSITY * COLUMN_TOP_M * width
    recharge = np.zeros(grid.n_cells)
    recharge[west] = flow_m3_s / np.asarray(grid.area)[west].sum()
    return one_layer_model(
        grid,
        ground=COLUMN_TOP_M,
        bottom=0.0,
        K=COLUMN_K_M_S,
        time=stepped_time(FRONT_PERIOD_S, FRONT_NPER, nstp=round(FRONT_NSTP * COLUMN_CELL_M / h)),
        initial=HeadRule("custom", COLUMN_HEAD_M),
        recharge=recharge,
        boundaries=(fixed_head("east", sides["east"], COLUMN_HEAD_M, FRONT_NPER),),
    )


def compare_front(played: Played) -> Comparison:
    """The concentration along the column, and at three probes at 20, 60 and 100 days."""
    x = np.asarray(played.model.grid.centres, dtype=float)[:, 0]
    computed = np.asarray(played.fields[FIELD], dtype=float)[:, 0, :]
    exact = np.stack([front_exact(x, t) for t in played.times])
    at_probe = [np.abs(x - probe) <= 0.5 * played.h + 1.0e-9 for probe in PROBE_X_M]
    periods = np.asarray(PROBE_PERIODS) - 1
    seen = np.stack([exact[periods][:, cells].mean(axis=1) for cells in at_probe])
    found = np.stack([computed[periods][:, cells].mean(axis=1) for cells in at_probe])
    reached = seen > SEEN
    order = np.argsort(x)
    return Comparison(
        {
            "rms_error": rms(computed - exact),
            "max_error": largest(computed - exact),
            "probe_relative_error": largest(found[reached] / seen[reached] - 1.0),
        },
        x[order],
        exact[-1, order],
        computed[-1, order],
        ("x (m)", "c / c0"),
    )


def build_decay(h: float, mesh: str) -> Model:
    """One closed cell of 1 m at rest; `h` cuts the time step, there is nothing to cut in space."""
    return one_layer_model(
        box_grid(mesh, 1.0, 1.0, 1.0),
        ground=1.0,
        bottom=0.0,
        K=1.0e-4,
        time=stepped_time(DECAY_PERIOD_S, DECAY_NPER, nstp=round(DECAY_NSTP / h)),
        initial=HeadRule("custom", 1.0),
    )


def compare_decay(played: Played) -> Comparison:
    """The concentration of the cell against the exponential, and against the implicit step."""
    computed = np.asarray(played.fields[FIELD], dtype=float)[:, 0, 0]
    exact = np.exp(-DECAY_1_S * played.times)
    steps = np.arange(1, DECAY_NPER + 1) * round(DECAY_NSTP / played.h)
    implicit = (1.0 + DECAY_1_S * played.times[-1] / steps[-1]) ** -steps
    return Comparison(
        {
            "relative_error": largest(computed / exact - 1.0),
            "implicit_step_relative_error": largest(computed / implicit - 1.0),
        },
        played.times / DAY_S,
        exact,
        computed,
        ("t (day)", "c / c0"),
    )


def build_strip(h: float, mesh: str) -> Model:
    """The strip under a uniform gradient: squares, skewed triangles, or their Voronoi cells."""
    grid = box_grid(mesh, STRIP_M, STRIP_WIDTH_M, h) if mesh == "regular" else skewed_grid(mesh)
    x, y = np.asarray(grid.centres, dtype=float).T
    head = ORIGIN_HEAD_M - GRADIENT * (x * np.cos(FLOW_ANGLE_RAD) + y * np.sin(FLOW_ANGLE_RAD))
    rim = np.unique(np.concatenate(list(boundary_sides(grid).values())))
    return one_layer_model(
        grid,
        ground=STRIP_TOP_M,
        bottom=0.0,
        K=STRIP_K_M_S,
        time=stepped_time(TRACK_PERIOD_S, TRACK_NPER),
        initial=HeadRule("custom", ORIGIN_HEAD_M),
        boundaries=(fixed_head("west", rim, head[rim], TRACK_NPER),),
    )


def compare_tracks(played: Played) -> Comparison:
    """The gap of the particles of the free cells to their straight path, over the way they went."""
    velocity = STRIP_K_M_S * GRADIENT / STRIP_POROSITY
    grid = played.model.grid
    rim = played.model.boundaries[0].cells
    tracks = played.tables["particle_tracks"].sort_values(["particle", "step"])
    # a record sits on an edge, so the middle of each segment tells the cell it crossed
    before = tracks.groupby("particle")[["x", "y"]].shift(1).fillna(tracks[["x", "y"]])
    middle = 0.5 * (before + tracks[["x", "y"]]).to_numpy(dtype=float)
    on_rim = np.isin(locate(grid, middle), rim)
    entered = np.asarray(tracks.assign(rim=on_rim).groupby("particle")["rim"].cummax(), dtype=bool)
    start = tracks.groupby("particle")[["x", "y"]].transform("first")
    free = ~entered & (tracks["time"] > 0.0).to_numpy()
    went = velocity * tracks["time"][free].to_numpy(dtype=float)
    x = (tracks["x"] - start["x"])[free].to_numpy(dtype=float) - went * np.cos(FLOW_ANGLE_RAD)
    y = (tracks["y"] - start["y"])[free].to_numpy(dtype=float) - went * np.sin(FLOW_ANGLE_RAD)
    gap = np.hypot(x, y)
    order = np.argsort(went)
    along = went + x * np.cos(FLOW_ANGLE_RAD) + y * np.sin(FLOW_ANGLE_RAD)
    # a path ends on the edge of the rim, or at the end of the run: elsewhere, the particle is lost
    last = tracks.groupby("particle").tail(1)
    ahead = 1e-3 * COLUMN_CELL_M * np.array([np.cos(FLOW_ANGLE_RAD), np.sin(FLOW_ANGLE_RAD)])
    end = last[["x", "y"]].to_numpy(dtype=float)
    on_the_rim = np.isin(locate(grid, end + ahead), rim) | np.isin(locate(grid, end - ahead), rim)
    ended = on_the_rim | (last["time"] >= played.times[-1] * (1.0 - 1e-9)).to_numpy()
    followed = set(last["particle"][ended]) & set(tracks["particle"][free])
    lost = grid.n_cells - rim.size - len(followed)
    return Comparison(
        {"path_relative_error": largest(gap / went), "free_cells_without_particle": float(lost)},
        went[order],
        went[order],
        along[order],
        ("q t / n (m)", "way along the flow (m)"),
    )


FRONT_SOLUTE = {
    "initial_concentration": 0.0,
    "recharge_concentration": 1.0,
    "porosity": COLUMN_POROSITY,
    "disp_long": DISPERSION_M2_S / VELOCITY_M_S,
    "scheme": "TVD",
}
# On a strip hundreds of cells long, the ILU(0) of the grid closure stalls on triangles.
LONG_STRIP = {
    "complexity": "simple",
    "linear_acceleration": "bicgstab",
    "reordering_method": "rcm",
    "preconditioner_levels": 20,
    "preconditioner_drop_tolerance": 1e-12,
    "inner_rclose": 1e-10,
}

FRONT = Case(
    id="ogata_banks_1d",
    title="Front of a solute in a column",
    source="Lapidus and Amundson (1952)",
    needs=frozenset({"east", "recharge", "head_rule"}),
    h=COLUMN_CELL_M,
    primary="rms_error",
    build=build_front,
    compare=compare_front,
    # twice the error at h; at the probes the 2.5 % of HydroModPy 2, whose inlet held the concentration
    limits={
        "modflow6": {"rms_error": 0.011, "max_error": 0.063, "probe_relative_error": 0.025},
        "modflow6_voronoi": {"rms_error": 0.011, "max_error": 0.041, "probe_relative_error": 0.025},
        "modflow_nwt": {"rms_error": 7.7e-4, "max_error": 0.032, "probe_relative_error": 0.0023},
    },
    # MODFLOW 6 on the Voronoi strip closes at 0.055 % (XT3D off, deep ILU)
    budget_limit=0.1,
    follow={
        "modflow6": ("modflow6_gwt", mf6_gwt.Options(**FRONT_SOLUTE), LABEL),
        "modflow_nwt": ("mt3dms", mt3dms.Options(**FRONT_SOLUTE), LABEL),
    },
    options={"modflow6": LONG_STRIP, "modflow_nwt": {"link": "mt3d_link.ftl"}},
)

CASES = {
    "ogata_banks_1d": FRONT,
    "ogata_banks_1d_upstream": dataclasses.replace(
        FRONT,
        id="ogata_banks_1d_upstream",
        title="Front of a solute in a column, upstream scheme on triangles",
        limits={
            "modflow6_irregular_tri": {
                "rms_error": 0.018,
                "max_error": 0.096,
                "probe_relative_error": 0.03,  # HydroModPy 2, whose inlet held the concentration
            }
        },
        follow={
            "modflow6": (
                "modflow6_gwt",
                mf6_gwt.Options(**(FRONT_SOLUTE | {"scheme": "upstream"})),
                LABEL,
            )
        },
        why="the TVD scheme of MODFLOW 6 does not converge on triangles: its error stays at 0.8 % of "
        "c0 from h = 0.1 m to h = 0.05 m, while the upstream scheme goes from 0.9 % to 0.5 %",
    ),
    "first_order_decay_0d": Case(
        id="first_order_decay_0d",
        title="First-order decay in a closed cell",
        source="Exponential decay",
        needs=frozenset({"head_rule"}),
        h=1.0,
        primary="relative_error",
        build=build_decay,
        compare=compare_decay,
        limits={"modflow6": {"relative_error": 0.005, "implicit_step_relative_error": 1e-8}},
        follow={
            "modflow6": (
                "modflow6_gwt",
                mf6_gwt.Options(
                    initial_concentration=1.0,
                    recharge_concentration=0.0,
                    porosity=0.25,
                    react_order=1,
                    decay_rate=f"{DECAY_1_S} 1/s",
                ),
                LABEL,
            )
        },
    ),
    "uniform_velocity_particles_1d": Case(
        id="uniform_velocity_particles_1d",
        title="Particles in a uniform flow",
        source="Pollock (1988)",
        needs=frozenset({"west", "head_rule"}),
        h=STRIP_CELL_M,
        primary="path_relative_error",
        build=build_strip,
        compare=compare_tracks,
        limits={
            label: {"path_relative_error": gap, "free_cells_without_particle": 0.0}
            for label, gap in {
                "modflow6": 1e-6,
                "modflow6_irregular_tri": 2e-6,
                "modflow6_voronoi": 2e-6,
                "modflow_nwt": 1.7e-5,
            }.items()
        },
        order=None,
        why="the method of Pollock is exact in a uniform flow: the error is the closure of the heads",
        follow={
            "modflow6": (
                "modflow6_prt",
                mf6_prt.Options(
                    porosity=STRIP_POROSITY,
                    track_times=[f"{10 * k} days" for k in range(1, TRACK_NPER + 1)],
                ),
                "particles",
            ),
            "modflow_nwt": ("modpath", modpath.Options(porosity=STRIP_POROSITY), "particles"),
        },
    ),
}
