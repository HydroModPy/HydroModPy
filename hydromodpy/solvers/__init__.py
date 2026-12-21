"""The solver contract, `Sim`, `StepView`, `solve` and `SOLVERS`.

A solver is a module with eight names and three to five functions:

    KIND = "flow"                       # or "transport"
    REQUIRES = ()                       # (("flow", "modflow6"),) for a transport on a flow
    SUPPORTS = frozenset({...})         # trait names the solver accepts
    MESHES = frozenset({"regular"})     # mesh engines it reads
    COLUMN = modflow_column             # the rule that places the column of the Model
    MUTABLE = frozenset({"K", "Sy"})    # Model fields a rerun may change, empty = no rerun
    WRITES = ("head", "drain")          # names of FIELDS it writes
    class Options(BaseModel): ...       # its section [solver.<name>]

    def build(model, options, call, upstream=()) -> Sim
    def run(sim, on_step=None) -> Sim
    def read(sim, store, keep) -> None
    def rerun(sim, model, call) -> Sim | None              # optional
    def observe(sim, requests) -> dict[str, np.ndarray]     # optional, one batch per run
    def locate(sim, x, y) -> tuple[int, int, int] | None    # optional, (layer, row, col)
    def top_active_layer(sim, row, col) -> int | None       # optional

`solve` takes a name of `SOLVERS` or a module, so a solver written next to a notebook
runs without being registered; it reads the entry points once per call and sets the
module itself on the Sim it returns, so `read` takes it directly. `check(module)`
lists what a module lacks of the contract.
"""

from __future__ import annotations

import shutil
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, create_model

from hydromodpy.call import Call
from hydromodpy.fields import FIELDS, SERIES
from hydromodpy.model import Model, changed
from hydromodpy.model.properties import require_positive_storage
from hydromodpy.registry import with_plugins
from hydromodpy.store import TABLES

NAMES = ("KIND", "REQUIRES", "SUPPORTS", "MESHES", "COLUMN", "MUTABLE", "WRITES", "Options")
FUNCTIONS = ("build", "run", "read")
OPTIONAL = ("rerun", "observe", "locate", "top_active_layer")


@dataclass
class Sim:
    """What every solver returns, one shape for all.

    `native` is the own state of the solver, documented at the top of its module, with
    no promise from one version to the next. `folder` is where the solver writes its
    files, moved into the run folder by `runs.record`. `solver` is the module of the
    solver once the Sim went through `solve`, its module name before.
    """

    model: Model
    options: BaseModel
    call: Call
    solver: ModuleType | str
    native: object
    folder: Path | None = None


@dataclass(frozen=True)
class StepView:
    """What `on_step` sees at each step or outer iteration of a flow solver."""

    time: float  # s since the start of the run, end of the step
    dt: float  # s
    iteration: int
    head: np.ndarray  # read-only view, (nlay, n)
    residual: np.ndarray | None
    native: object  # solver-specific, no promise across versions


@dataclass(frozen=True)
class Request:
    """One quantity asked of a solver after a run, served by `observe` in one batch.

    `id` keys the answer. `name` is a field or series name (`head`, `discharge`, `stage`,
    `volume`, a budget term). `support` is `domain`, `cell`, `station`, `lake` or `reach`;
    `key` names the lake, reach or station, `cell` is (layer, row, col) with row 0 on a
    mesh without rows. `times` is `"all"`, `"last"` or a tuple of step indices.
    """

    id: str
    name: str
    support: str
    key: str | None = None
    cell: tuple[int, int, int] | None = None
    times: object = "all"


class ProcessOptions(BaseModel):
    """[[simulation.process]] one process of the run and the solver that plays it."""

    model_config = ConfigDict(extra="forbid")
    id: str = "flow_main"
    kind: str = "flow"
    solvers: list[str] = Field(
        default_factory=lambda: ["modflow6"],
        description="Names of SOLVERS; the first plays the process.",
    )


def execute(args: list[str], folder: Path, call: Call, limit_s: float | None, label: str) -> str:
    """Run a solver binary in its folder and return its output.

    The binary runs in its own process group, so a stop of the call, the time limit or
    Ctrl-C kills it with its children. `FORT_BUFFERED` is set for the child only.
    """
    import os
    import subprocess
    import time

    from hydromodpy.call import check_stop
    from hydromodpy.errors import SolverError
    from hydromodpy.platform import group_options, kill_process_tree

    exe = Path(args[0])
    if not exe.is_file():
        raise SolverError(
            f"the {label} binary {exe} is missing, install it in {exe.parent}", code="E403"
        )
    proc = subprocess.Popen(
        [str(a) for a in args],
        cwd=folder,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env={**os.environ, "FORT_BUFFERED": "TRUE"},
        text=True,
        **group_options(),
    )
    started = time.monotonic()
    try:
        while True:
            try:
                text, _ = proc.communicate(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                if limit_s is not None and time.monotonic() - started > limit_s:
                    raise SolverError(
                        f"{label} ran over {limit_s} s, raise solve_time_limit_s or the seconds of the call",
                        code="E402",
                    ) from None
                check_stop(call)
    except BaseException:
        kill_process_tree(proc.pid)
        proc.communicate()
        raise
    if "normal termination" not in text.lower():
        tail = " ".join(text.strip().splitlines()[-3:])
        raise SolverError(
            f"{label} did not end normally ({tail}), read the listing in {folder}", code="E401"
        )
    return text


EXTINCTION_DEPTH_M = 1.0
"""The only extinction depth the solver sections take: the one of the Model is what is written."""

DEPTH_REFUSAL = (
    "the depth where evapotranspiration stops belongs to the model: "
    "set [flow.sinks_sources.etp] extinction_depth"
)


@contextmanager
def work_folder(call: Call, name: str) -> Iterator[Path]:
    """A folder no other run uses, where a build writes; it goes when the build fails."""
    folder = Path(call.root) / ".hmp" / "work" / uuid.uuid4().hex[:12] / name
    folder.mkdir(parents=True)
    try:
        yield folder
    except BaseException:
        shutil.rmtree(folder.parent, ignore_errors=True)
        raise


def known_solvers():
    """SOLVERS and the solver modules of the `hydromodpy.solver` entry points, frozen."""
    return with_plugins("solver", SOLVERS)


def module_of(name: str | ModuleType, known=None) -> ModuleType:
    """The module of a solver name or module path, or the module itself."""
    if isinstance(name, ModuleType):
        return name
    known = known_solvers() if known is None else known
    if name in known:
        return known[name]
    by_path = {module.__name__: module for module in known.values()}
    if name in by_path:
        return by_path[name]
    raise KeyError(f"no solver named {name!r}; the solvers are {sorted(known)}")


def check(module: ModuleType) -> list[str]:
    """What a module lacks of the solver contract, one sentence per gap. Empty is good."""
    problems = [f"no {n}" for n in (*NAMES, *FUNCTIONS) if not hasattr(module, n)]
    if problems:
        return problems
    if module.KIND not in ("flow", "transport"):
        problems.append(f"KIND is {module.KIND!r}, not flow or transport")
    if not issubclass(module.Options, BaseModel):
        problems.append("Options is not a Pydantic model")
    unknown = [w for w in module.WRITES if w not in FIELDS and w not in SERIES and w not in TABLES]
    if unknown:
        problems.append(f"WRITES names fields, series or tables that do not exist: {unknown}")
    if module.MUTABLE and not hasattr(module, "rerun"):
        problems.append("MUTABLE is not empty but there is no rerun")
    for f in (*FUNCTIONS, *OPTIONAL):
        if hasattr(module, f) and not callable(getattr(module, f)):
            problems.append(f"{f} is not a function")
    return problems


def check_storage(model: Model) -> None:
    """Refuse a zero storage in a transient run, on a built Model as on `replace(model, Sy=...)`."""
    active = np.asarray(model.column.idomain) > 0
    require_positive_storage(
        model.Sy, model.Ss, active=active, convertible=active, steady=model.time.steady
    )


def solve(
    model: Model,
    name: str | ModuleType,
    options: BaseModel,
    call: Call,
    upstream: tuple = (),
    previous: Sim | None = None,
    on_step=None,
    build_only: bool = False,
) -> Sim:
    """Build and run a solver on a Model. A previous Sim is rerun when only MUTABLE fields moved."""
    known = known_solvers()  # the entry points are read once per call
    s = module_of(name, known)
    if "properties" in s.SUPPORTS:
        check_storage(model)
    sim = None
    if previous is not None and s.MUTABLE and changed(previous.model, model) <= s.MUTABLE:
        sim = s.rerun(previous, model, call)
    if sim is None:
        with call.clock.span("build"):
            sim = s.build(model, options, call, upstream)
    sim.solver = s
    if build_only:
        return sim
    with call.clock.span("solve"):
        return s.run(sim, on_step)


def read(sim: Sim, store, keep: frozenset[str] | None = None) -> None:
    """Hand the results of a run to a store, through the module that built it."""
    solver = sim.solver
    module = solver if isinstance(solver, ModuleType) else module_of(solver)
    module.read(sim, store, keep)


def solver_section():
    """The Pydantic class of the [solver] section: common keys and one optional section per solver."""
    extra = {name: (module.Options | None, None) for name, module in known_solvers().items()}
    return create_model(
        "SolverSection",
        __config__=ConfigDict(extra="forbid"),
        backend=(str | None, Field(None, description="Name of SOLVERS that plays the flow.")),
        sink_fill=(
            bool,
            Field(False, description="Keep a zero-conductance drain in each closed depression."),
        ),
        drain_bed_thickness_m=(
            float,
            Field(1.0, gt=0, description="Bed thickness a K-derived drain conductance crosses, m."),
        ),
        drain_conductance_floor_m2_s=(
            float,
            Field(1e-12, ge=0, description="Least drain conductance, m2/s."),
        ),
        drain_band_depth_m=(
            float,
            Field(0.0, ge=0, description="Depth of the drain band under the ground, m."),
        ),
        **extra,
    )


from . import boussinesq, mf6, nwt, reservoir, rules  # noqa: E402  (the modules read Sim above)

SOLVERS = {
    "modflow6": mf6,
    "modflow_nwt": nwt,
    "boussinesq": boussinesq,
    "linear_reservoir": reservoir,
}
RULES = rules.RULES
