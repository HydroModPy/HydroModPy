"""The solver contract, `Sim`, `StepView`, `solve`, and the solvers of flow and of transport.

Each family has its folder, `modflow6/`, `modflow_nwt/` and `boussinesq/`. There `flow.py` is the
flow, `solute.py` and `particles.py` are the transports that follow it. `reservoir.py` holds the
linear reservoir alone.

A solver is a module with eight names, nine for a flow, and three to five functions:

    KIND = "flow"                       # or "transport"
    REQUIRES = ()                       # what a transport needs of its flow, see below
    SUPPORTS = frozenset({...})         # trait names the solver accepts
    BOUNDARY_TYPES = (FixedHead, Drain)     # of a flow: the classes of `model.boundaries` it reads
    MESHES = frozenset({"regular"})     # mesh engines it reads
    COLUMN = layered_column             # the rule that places the column of the Model
    MUTABLE = frozenset({"K", "Sy"})    # Model fields a rerun may change, empty = no rerun
    WRITES = ("head", "drain")          # names of FIELDS it writes
    class Options(Options): ...         # its section, with the key that names it

    def build(model, options, call, upstream=()) -> Sim
    def run(sim, on_step=None) -> Sim
    def read(sim, store, keep) -> None
    def rerun(sim, model, call) -> Sim | None              # optional; None = build again
    def observe(sim, requests) -> dict[str, np.ndarray]     # optional, one batch per run
    def locate(sim, x, y) -> tuple[int, int, int] | None    # optional, (layer, row, col)
    def top_active_layer(sim, row, col) -> int | None       # optional

A transport moves a solute or particles in the water of a flow that is solved already, the
one Sim of `upstream`. Its `REQUIRES` has two kinds of pairs. `("flow", "modflow6")` names a
flow solver it can follow, and any one of them is enough; without such a pair it follows any
flow. `("field", "face_flow")` names a field its flow has to compute, and all are needed. Three
optional names go with it:

    def build(model, options, call, upstream=(), label=None) -> Sim   # label of its table
    def flow_options(options) -> options    # of a transport: the flow options it needs on
    def foresee(model, options, label) -> None  # of a transport: refuses before the flow is solved
    FORCINGS = ("recharge", "wells")        # of a flow: what a function may change at each step

A flow with `FORCINGS` takes `run(sim, on_step=None, forcing=None)`, see `solvers/forcing.py`.

`solve` takes a name of `SOLVERS`, or of `TRANSPORTS` when it gets an `upstream`, or a module,
so a solver written next to a notebook runs without being registered; it reads the entry
points once per call and sets the module itself on the Sim it returns, so `read` takes it
directly. `check(module)` lists what a module lacks of the contract. A rerun is tried when the
fields that moved are within `MUTABLE` once `LABEL_FIELDS`, the fields that carry no number
for a solver, are left out.

A module that runs a program or a library declares `BINARIES`, their stems (a library starts
with `lib`), so their digests enter the solution key of a run.
"""

from __future__ import annotations

import os
import shutil
import time
import uuid
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType, ModuleType
from typing import Annotated, Union

import numpy as np
from pydantic import BaseModel, Field

from hydromodpy.call import Call
from hydromodpy.errors import SolverError
from hydromodpy.events import doing, note
from hydromodpy.fields import FIELDS, SERIES
from hydromodpy.model import Model, changed
from hydromodpy.model.initial import CyclicStart, HeadRule, PriorState, SteadyStart
from hydromodpy.model.periods import varying
from hydromodpy.model.properties import require_positive_storage
from hydromodpy.registry import with_plugins
from hydromodpy.store import TABLES

# %% constants
NAMES = ("KIND", "REQUIRES", "SUPPORTS", "MESHES", "COLUMN", "MUTABLE", "WRITES", "Options")
FUNCTIONS = ("build", "run", "read")
OPTIONAL = ("rerun", "observe", "locate", "top_active_layer", "flow_options", "foresee")
KINDS = ("flow", "transport")

LABEL_FIELDS = frozenset({"params", "etp", "runoff", "catchment_runoff", "thickness"})
"""Model fields that carry no number for a solver, so `solve` leaves them out of `changed`:
`params` holds the declared values as a label, and `etp`, `runoff`, `catchment_runoff` and
`thickness` are inputs of the Model build, already spread on `evaporation`, the lakes and rivers,
and `column`; no solver reads them, a rebuild that moves them moves those fields too."""


# %% what a solver returns and is asked
@dataclass
class Sim:
    """What every solver returns, one shape for all.

    Parameters
    ----------
    model : Model
        Model the solver runs.
    options : BaseModel
        Options of the solver, from the `[solver]` table, or a `[transport.<label>]` one for a
        transport.
    call : Call
        Bounds and observers of the run.
    solver : ModuleType | str
        Module of the solver once the Sim went through `solve`, its name or its module path before.
    native : object
        Own state of the solver, documented at the top of its module, with no promise from one
        version to the next.
    folder : Path | None, optional
        Folder where the solver writes its files, moved into the run folder when it is kept.
    applied_forcing : Path | None, optional
        File of the forcings a function set during the run (`solvers/forcing.py`), None without one.
    """

    model: Model
    options: BaseModel
    call: Call
    solver: ModuleType | str
    native: object
    folder: Path | None = None
    applied_forcing: Path | None = None


@dataclass(frozen=True)
class StepView:
    """What `on_step` sees at each step or outer iteration of a flow solver.

    Parameters
    ----------
    time : float
        Time of the end of the step since the start of the run, in s.
    dt : float
        Length of the step, in s.
    iteration : int
        Number of the step or of the outer iteration, as the solver counts it.
    head : np.ndarray
        Head of each cell, read-only, (nlay, n).
    residual : np.ndarray | None
        Residual of the balance of each cell, None when the solver gives none.
    native : object
        Object specific to the solver, with no promise across versions.
    """

    time: float  # s since the start of the run, end of the step
    dt: float  # s
    iteration: int
    head: np.ndarray  # read-only, (nlay, n)
    residual: np.ndarray | None
    native: object  # solver-specific, no promise across versions


@dataclass(frozen=True)
class Request:
    """One quantity asked of a solver after a run, served by `observe` in one batch.

    Parameters
    ----------
    id : str
        Key of the answer.
    name : str
        Name of a field or of a series, such as `head`, `discharge`, `stage`, `volume` or a budget
        term.
    support : str
        Where the quantity is read: `domain`, `cell`, `station`, `lake` or `reach`.
    key : str | None, optional
        Name of the lake, reach or station, None otherwise.
    cell : tuple[int, int, int] | None, optional
        Cell as (layer, row, col), row 0 on a mesh without rows.
    times : object, optional
        `"all"`, `"last"` or a tuple of step indices.
    """

    id: str
    name: str
    support: str
    key: str | None = None
    cell: tuple[int, int, int] | None = None
    times: object = "all"


def time_limit(options: BaseModel, call: Call) -> float | None:
    """Give the seconds one solve may take, None without a limit.

    The least of the `time_limit` of the options, of the seconds of the call and of what is
    left before its deadline, so a solve never runs past what the call allows.

    Parameters
    ----------
    options : BaseModel
        Options of the flow solver, which a transport shares, from `[solver]`.
    call : Call
        Bounds of the run, with its seconds and its deadline. From `Sim.call` or `Sim.native`.

    Returns
    -------
    float | None
        Seconds, None when nothing limits the solve.
    """
    limits = [options.time_limit, call.bounds.seconds]
    if call.deadline is not None:
        limits.append(max(call.deadline - time.monotonic(), 0.0))
    given = [float(limit) for limit in limits if limit is not None]
    return min(given) if given else None


# %% running a binary
LAST_LINES = 8
"""Lines of the output of a program that failed in its error: they hold its own error report."""


def execute(
    args: list[str],
    folder: Path,
    call: Call,
    limit_s: float | None,
    label: str,
    last_words: str = "normal termination",
    exit_codes: Mapping[int, str] = MappingProxyType({}),
) -> str:
    """Run a solver binary in its folder and return its output, refused without its `last_words`.

    `exit_codes` gives the error code of the exit codes that do not mean E401, no convergence.

    The binary runs in its own process group, so a stop of the call, the time limit or
    Ctrl-C kills it with its children. `FORT_BUFFERED` is set for the child only.

    Parameters
    ----------
    args : list[str]
        Command line, the path of the binary first.
    folder : Path
        Folder the binary runs in.
    call : Call
        Stop flag of the run, checked while the binary runs. From `Sim.call` or `Sim.native`.
    limit_s : float | None
        Longest time the binary may take, in s, None without a limit, from `solvers.time_limit`.
    label : str
        Name of the program in the error messages.
    last_words : str, optional
        Text the output must hold, compared in lower case.
    exit_codes : Mapping[int, str], optional
        Error code of the exit codes that do not mean E401, no convergence. Set in
        `solvers.modflow6.run_modflow.binary_steps`.

    Returns
    -------
    str
        Output of the binary, its standard error merged in.

    Raises
    ------
    SolverError
        When the binary is missing or ended by a signal, runs over the time limit or does not end
        normally.
    """
    import subprocess

    from hydromodpy.call import check_stop
    from hydromodpy.platform import group_options, kill_process_tree

    exe = Path(args[0])
    if not exe.is_file():
        raise SolverError(
            f"the {label} binary {exe} is missing, run `hmp install-binaries`", code="E403"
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
                wait = (
                    0.2
                    if limit_s is None
                    else min(0.2, max(limit_s - time.monotonic() + started, 0))
                )
                text, _ = proc.communicate(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                if limit_s is not None and time.monotonic() - started > limit_s:
                    raise SolverError(
                        f"{label} ran over {limit_s} s, raise [solver] time_limit or the seconds of the call",
                        code="E402",
                    ) from None
                check_stop(call)
    except BaseException:
        kill_process_tree(proc.pid)
        proc.communicate()
        raise
    if proc.returncode < 0:
        raise SolverError(
            f"{label} was ended by signal {-proc.returncode} in {folder}, look for a lack of memory",
            code="E403",
        )
    if last_words not in text.lower():
        tail = " ".join(" ".join(text.strip().splitlines()[-LAST_LINES:]).split())
        raise SolverError(
            f"{label} did not end normally ({tail}), read the listing in {folder}",
            code=exit_codes.get(proc.returncode, "E401"),
        )
    return text


@contextmanager
def work_folder(call: Call, name: str) -> Iterator[Path]:
    """A folder no other run uses, where a build writes; it goes when the build fails.

    Parameters
    ----------
    call : Call
        Call of the run, whose `work` folder, else `<root>/.hmp/work`, takes the new one.
    name : str
        Name of the folder, inside a new folder of random name.

    Yields
    ------
    Path
        Created folder, removed with its parent when the block fails.
    """
    base = call.work or Path(call.root) / ".hmp" / "work"
    folder = base / uuid.uuid4().hex[:12] / name
    folder.mkdir(parents=True)
    try:
        yield folder
    except BaseException:
        shutil.rmtree(folder.parent, ignore_errors=True)
        raise


def bring(files: Iterable[Path], folder: Path) -> None:
    """Put files of a finished flow in the folder of the transport that reads them.

    A hard link costs no disk, and a head or budget file has several GB on a long run. The
    file is copied when the disk cannot link it.

    Parameters
    ----------
    files : Iterable[Path]
        Files of the finished flow.
    folder : Path
        Folder of the transport, which gets a hard link of each file, or a copy. From
        `solvers.work_folder`.

    Raises
    ------
    SolverError
        When a file of the flow is gone.
    """
    for file in files:
        if not file.is_file():
            raise SolverError(
                f"the transport reads {file.name} of its flow, which is gone; "
                "set [run] keep_solver_files = true",
                code="E406",
            )
        try:
            (folder / file.name).hardlink_to(file)
        except OSError:
            shutil.copy2(file, folder / file.name)


# %% finding a solver
def known_solvers(kind: str = "flow"):
    """The solvers of one kind and the plugins of `hydromodpy.solver` of this kind, frozen.

    Parameters
    ----------
    kind : str, optional
        Kind of the solvers, `"flow"` or `"transport"`.

    Returns
    -------
    MappingProxyType
        Solver modules by name, read-only, plugins included.
    """
    known = with_plugins("solver", {"flow": SOLVERS, "transport": TRANSPORTS}[kind])
    return MappingProxyType({name: s for name, s in known.items() if s.KIND == kind})


def module_of(name: str | ModuleType, known=None) -> ModuleType:
    """The module of a solver name or module path, or the module itself. A flow by default.

    Parameters
    ----------
    name : str | ModuleType
        Name or module path of a solver, or the module itself.
    known : Mapping[str, ModuleType] | None, optional
        Solvers to look in, by name, None for the flow solvers. Set in `solvers._module_of_sim` or
        `solvers.solve`.

    Returns
    -------
    ModuleType
        Module of the solver.

    Raises
    ------
    KeyError
        When no known solver has this name.
    """
    if isinstance(name, ModuleType):
        return name
    known = known_solvers() if known is None else known
    if name in known:
        return known[name]
    by_path = {module.__name__: module for module in known.values()}
    if name in by_path:
        return by_path[name]
    raise KeyError(f"no solver named {name!r}; the solvers are {sorted(known)}")


def name_of(module: ModuleType) -> str:
    """The name a user gives to a solver module, the name of its file when it is not registered.

    Parameters
    ----------
    module : ModuleType
        Module of a solver. From `solvers._module_of_sim` or `solvers.module_of`.

    Returns
    -------
    str
        Registered name of the solver, else the name of its module file.
    """
    known = known_solvers(module.KIND)
    return next((n for n, m in known.items() if m is module), module.__name__.rpartition(".")[2])


def _module_of_sim(sim: Sim) -> ModuleType:
    """The solver of a Sim, a flow or a transport: a Sim built directly holds its module path.

    Parameters
    ----------
    sim : Sim
        Built or solved run, of a flow or of a transport.

    Returns
    -------
    ModuleType
        Module of its solver.
    """
    if isinstance(sim.solver, ModuleType):
        return sim.solver
    return module_of(sim.solver, {**known_solvers(), **known_solvers("transport")})


# %% checks before a solve
def check(module: ModuleType) -> list[str]:
    """What a module lacks of the solver contract, one sentence per gap. Empty is good.

    Parameters
    ----------
    module : ModuleType
        Module to hold against the solver contract.

    Returns
    -------
    list[str]
        One sentence per gap, empty when the module is complete.
    """
    problems = [f"no {n}" for n in (*NAMES, *FUNCTIONS) if not hasattr(module, n)]
    if problems:
        return problems
    if module.KIND not in KINDS:
        problems.append(f"KIND is {module.KIND!r}, not flow or transport")
    if module.KIND == "flow" and not hasattr(module, "BOUNDARY_TYPES"):
        problems.append("no BOUNDARY_TYPES")
    if any(need not in ("flow", "field") for need, _ in module.REQUIRES):
        problems.append('REQUIRES holds a pair that is not ("flow", solver) or ("field", name)')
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
    """Refuse a zero storage in a transient run, on a built Model as on `replace(model, Sy=...)`.

    Parameters
    ----------
    model : Model
        Model of the run, whose `Sy` and `Ss` are checked on its active cells. From
        `Prepared.model`.
    """
    active = np.asarray(model.column.idomain) > 0
    require_positive_storage(
        model.Sy, model.Ss, active=active, convertible=active, steady=model.time.steady
    )


CONTENT_TRAITS = {
    "lake": lambda model: bool(model.lakes),
    "sfr": lambda model: bool(model.rivers),
    "flow_barriers": lambda model: bool(model.barriers),
    "k_tensor": lambda model: model.K22 is not None or bool(model.angles),
    "wells": lambda model: bool(model.wells),
    "recharge": lambda model: model.recharge is not None and bool(np.any(model.recharge)),
    "start_level": lambda model: (
        isinstance(model.initial, HeadRule) and model.initial != HeadRule("top")
    ),
    "steady_start": lambda model: isinstance(model.initial, SteadyStart),
    "cyclic_start": lambda model: isinstance(model.initial, CyclicStart),
    "prior_state": lambda model: isinstance(model.initial, PriorState),
}
"""The trait each part of a built Model asks for, by the names of `SUPPORTS`."""


def check_content(model: Model, solver: ModuleType) -> None:
    """Refuse (E407) a part of the Model the flow solver would drop without a word.

    The rules refuse a project that asks for it. This one also holds for a Model a script
    changed or gave to another solver.

    Parameters
    ----------
    model : Model
        Model of the run. From `Prepared.model`.
    solver : ModuleType
        Module of the flow solver. From `solvers.module_of`.

    Raises
    ------
    SolverError
        When the Model holds a part or a boundary the solver does not read (E407), or a boundary
        that does not say what varies in time (E405).
    """
    dropped = [
        name for name, uses in CONTENT_TRAITS.items() if name not in solver.SUPPORTS and uses(model)
    ]
    read = tuple(getattr(solver, "BOUNDARY_TYPES", ()))
    dropped += sorted({type(b).__name__ for b in model.boundaries if not isinstance(b, read)})
    if dropped:
        raise SolverError(
            f"{name_of(solver)} does not read {', '.join(dropped)} of this model: take it out of "
            "the model, or run a solver that lists it in SUPPORTS or BOUNDARY_TYPES",
            code="E407",
        )
    for boundary in model.boundaries:
        varying(boundary)  # refused here, not only on the day a run is cut in windows


def check_uptake(model: Model, solver: ModuleType) -> None:
    """Refuse (E407) an uptake the flow solver would drop: a negative recharge gives one too.

    Parameters
    ----------
    model : Model
        Model of the run. From `Prepared.model`.
    solver : ModuleType
        Module of the flow solver. From `solvers.module_of`.

    Raises
    ------
    SolverError
        When the Model asks for evapotranspiration and the solver takes none (E407).
    """
    asked = model.evaporation is not None and bool(np.any(model.evaporation.rate > 0.0))
    if not asked or "etp" in solver.SUPPORTS:
        return
    others = sorted(n for n, module in known_solvers().items() if "etp" in module.SUPPORTS)
    raise SolverError(
        f"{name_of(solver)} takes no water from the aquifer by evapotranspiration, and this model asks "
        "for some, as a negative recharge does: correct the record, or run "
        f"{' or '.join(others)}",
        code="E407",
    )


def refuse_the_flow(transport: str, requires: tuple, flow: str, writes: tuple[str, ...]) -> None:
    """Refuse (E407) a flow a transport cannot follow: another solver, or a field it lacks.

    Parameters
    ----------
    transport : str
        Name of the transport. From `solvers.name_of` or set in
        `solvers.rules.refuse_a_transport_its_flow_does_not_feed`.
    requires : tuple
        `REQUIRES` of the transport, pairs `("flow", solver)` or `("field", name)`. From
        `solvers.known_solvers` or `solvers.module_of`.
    flow : str
        Name of the flow solver.
    writes : tuple[str, ...]
        `WRITES` of the flow solver. From `solvers.known_solvers` or `solvers.module_of`.

    Raises
    ------
    SolverError
        When the transport follows another solver or reads a field the flow does not compute (E407).
    """
    flows = [name for need, name in requires if need == "flow"]
    if flows and flow not in flows:
        raise SolverError(
            f"the transport {transport} follows a flow of {' or '.join(flows)}, not of {flow}; "
            f'set [solver] name = "{flows[0]}" or remove the transport',
            code="E407",
        )
    missing = [name for need, name in requires if need == "field" and name not in writes]
    if missing:
        raise SolverError(
            f"the transport {transport} reads {', '.join(missing)}, which the flow solver {flow} "
            "does not compute; run the flow with a solver that does, or remove the transport",
            code="E407",
        )


def _check_upstream(s: ModuleType, transport: str, upstream: tuple) -> None:
    """Refuse a transport that does not follow exactly one solved flow it can read.

    Parameters
    ----------
    s : ModuleType
        Module of the transport. From `solvers.module_of`.
    transport : str
        Name of the transport. From `solvers.name_of`.
    upstream : tuple
        Sims the transport follows, one solved flow expected. Set in
        `pipeline.run._solve_and_record`.

    Raises
    ------
    SolverError
        When there is not exactly one flow, or one the transport cannot follow (E407).
    """
    if len(upstream) != 1:
        raise SolverError(
            f"the transport {transport} follows one solved flow and got {len(upstream)}, "
            "give upstream=(sim,) with the Sim of the flow",
            code="E407",
        )
    flow = module_of(upstream[0].solver)
    refuse_the_flow(transport, s.REQUIRES, name_of(flow), flow.WRITES)


# %% solving and reading
def play(sim: Sim, on_step=None, forcing=None) -> Sim:
    """Run a built simulation. `forcing` is a function that sets forcings at each step.

    Parameters
    ----------
    sim : Sim
        Built run. Set in `pipeline.run._solve_and_record` or `solvers.solve`.
    on_step : Callable[[StepView], object] | None, optional
        Function called with each step as it ends. From `Asked.on_step`.
    forcing : Callable | None, optional
        Function that sets the forcings at each step, see `solvers/forcing.py`. From
        `Asked.forcing`.

    Returns
    -------
    Sim
        Sim the solver returns after the run.

    Raises
    ------
    SolverError
        When a forcing is given to a solver that cannot change one during a run (E407).
    """
    s = _module_of_sim(sim)
    with doing(sim.call, "solve"):
        if forcing is None:
            return s.run(sim, on_step)
        if not getattr(s, "FORCINGS", ()):
            raise SolverError(
                f"{name_of(s)} cannot change a forcing during a run, "
                "use modflow6 or write the forcing in the model",
                code="E407",
            )
        return s.run(sim, on_step, forcing=forcing)


def solve(
    model: Model,
    name: str | ModuleType,
    options: BaseModel,
    call: Call,
    upstream: tuple = (),
    previous: Sim | None = None,
    on_step=None,
    forcing=None,
    build_only: bool = False,
    label: str | None = None,
) -> Sim:
    """Build and run a solver on a Model. A previous Sim is rerun when only MUTABLE fields moved.

    A transport takes the Sim of its flow in `upstream`. `on_step` sees each step as it ends,
    and `forcing` sets forcings at the start of each step (`solvers/forcing.py`). `label` is
    the name of the [transport.<label>] table: the solute or the particles in the store.
    `previous` is rerun only with its own options, when the fields that moved are within
    `MUTABLE` once the `LABEL_FIELDS` are left out; the solver's `rerun` refuses (None) any finer case it
    cannot serve, and `solve` builds then.

    Parameters
    ----------
    model : Model
        Model to solve.
    name : str | ModuleType
        Name of a solver of `SOLVERS`, or of `TRANSPORTS` with an `upstream`, or a module.
    options : BaseModel
        Options of the solver, from `[solver]` or `[transport.<label>]`.
    call : Call
        Bounds and observers of the run.
    upstream : tuple, optional
        Solved flow a transport follows, `(sim,)`, empty for a flow.
    previous : Sim | None, optional
        Sim to run again with its own options when only `MUTABLE` fields moved, `LABEL_FIELDS` left
        out.
    on_step : Callable[[StepView], object] | None, optional
        Function called with each step as it ends.
    forcing : Callable | None, optional
        Function that sets the forcings at the start of each step (`solvers/forcing.py`).
    build_only : bool, optional
        True to stop after the build, without running.
    label : str | None, optional
        Name of the `[transport.<label>]` table, the solute or the particles in the store.

    Returns
    -------
    Sim
        Sim of the run, built only when `build_only`.
    """
    known = known_solvers("transport" if upstream else "flow")
    if not upstream and isinstance(name, str) and name not in known and name in TRANSPORTS:
        known = TRANSPORTS  # refused just below, with what is missing: its upstream
    s = module_of(name, known)
    if s.KIND == "transport":
        _check_upstream(s, name_of(s), upstream)
    if "properties" in s.SUPPORTS:
        check_storage(model)
    if s.KIND == "flow":
        check_uptake(model, s)
        check_content(model, s)
    sim = None
    if (
        previous is not None
        and previous.options == options
        and s.MUTABLE
        and changed(previous.model, model) - LABEL_FIELDS <= s.MUTABLE
    ):
        sim = s.rerun(previous, model, call)
    if sim is None:
        with doing(call, "build"):
            note(name_of(s) if label is None else f"{name_of(s)}, {label}")
            named = {"label": label} if s.KIND == "transport" else {}
            sim = s.build(model, options, call, upstream, **named)
    sim.solver = s
    if build_only:
        return sim
    return play(sim, on_step, forcing)


def read(sim: Sim, store, keep: frozenset[str] | None = None) -> None:
    """Hand the results of a run to a store, through the module that built it.

    Parameters
    ----------
    sim : Sim
        Solved run.
    store : store.Store
        Store that receives the results.
    keep : frozenset[str] | None, optional
        Names of the results to write, None for all.
    """
    _module_of_sim(sim).read(sim, store, keep)


def options_class(kind: str = "flow"):
    """Give the type of a `[solver]` table or of a `[transport.<label>]` one.

    It is the options of any solver of the kind, picked by the key that names it (`name` for a flow,
    `solver` for a transport).

    Parameters
    ----------
    kind : str, optional
        Kind of the solvers, `"flow"` or `"transport"`.

    Returns
    -------
    type
        Options class of the only solver, else a union of the classes with this key as
        discriminator.
    """
    key = {"flow": "name", "transport": "solver"}[kind]
    classes = tuple(module.Options for module in known_solvers(kind).values())
    return Annotated[Union[classes], Field(discriminator=key)] if len(classes) > 1 else classes[0]  # noqa: UP007


# the modules of the solvers read Sim above, so they come last
from . import reservoir, rules  # noqa: E402
from .boussinesq import flow as boussinesq_flow  # noqa: E402
from .modflow6 import flow as modflow6_flow  # noqa: E402
from .modflow6 import particles as modflow6_particles  # noqa: E402
from .modflow6 import solute as modflow6_solute  # noqa: E402
from .modflow_nwt import flow as nwt_flow  # noqa: E402
from .modflow_nwt import particles as nwt_particles  # noqa: E402
from .modflow_nwt import solute as nwt_solute  # noqa: E402

# %% registry
SOLVERS = {
    "modflow6": modflow6_flow,
    "modflow_nwt": nwt_flow,
    "boussinesq": boussinesq_flow,
    "linear_reservoir": reservoir,
}
DEFAULT_SOLVER = "modflow6"
"""The solver of a project that names none."""
PACKAGES = ("flopy", "scipy")
"""The Python packages the solvers compute with. Their versions may move a number."""
TRANSPORTS = {
    modflow6_solute.TRANSPORT: modflow6_solute,
    modflow6_particles.TRANSPORT: modflow6_particles,
    nwt_particles.TRANSPORT: nwt_particles,
    nwt_solute.TRANSPORT: nwt_solute,
}
RULES = rules.RULES
