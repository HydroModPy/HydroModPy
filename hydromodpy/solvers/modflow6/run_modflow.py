"""Run a MODFLOW 6 simulation written on disk, and give its outputs one time step at a time.

There are two runners and one result. `library_steps` (the default) runs libmf6 in a process
of its own (`libmf6_process.py`) and receives the budget of each step from memory: MODFLOW 6
writes no budget file, which is most of its time on a long transient. `binary_steps` runs
the mf6 program and reads the budget file it wrote. Both yield the same `Step`, so the
code that averages the periods does not know which one ran.

`open_forcing` opens a run whose forcings a function sets (`solvers/forcing.py`), and refuses what
MODFLOW 6 cannot do then.

A flow is in m3/s and positive when water enters the aquifer. Head is in m, time in s.
Reference: Langevin et al. (2017), USGS Techniques and Methods 6-A55.
"""

from __future__ import annotations

import json
import pickle
import re
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from time import monotonic

import numpy as np

from hydromodpy.call import Call, check_stop
from hydromodpy.errors import SolverError
from hydromodpy.events import count, warn
from hydromodpy.platform import bin_dir, binary_name, group_options, kill_process_tree
from hydromodpy.solvers import Sim, execute, forcing, time_limit
from hydromodpy.solvers.modflow6 import libmf6_process
from hydromodpy.solvers.modflow6.lakes import lake_bands
from hydromodpy.solvers.modflow6.results import (
    LAKE_CONNECTION_FLOW,
    SPECIFIC_DISCHARGE_FIELDS,
    Step,
)
from hydromodpy.solvers.modflow_files import COMPONENTS, component, saved_heads
from hydromodpy.store import SENTINEL

FACE_FLOW = "FLOW-JA-FACE"
SATURATION = "DATA-SAT"
SPECIFIC_DISCHARGE = "DATA-SPDIS"
LAKE_ROWS = "LAK-ROWS"
NOT_A_TERM = (FACE_FLOW, SATURATION, SPECIFIC_DISCHARGE, LAKE_ROWS)
"""Records of the budget that are not a term of the water balance of a cell."""

MODFLOW_VERSION = "6.8.2"
"""The MODFLOW 6 HydroModPy is tried with. libmf6 names its variables as this version does, so another
one is refused; the mf6 program reads and writes documented files, so another one only warns."""

INPUT_STOP = 2
"""Exit code of MODFLOW 6 when it refuses an input."""

ERROR_LINES = 20
"""Last lines of the MODFLOW 6 output that an error message shows."""


def _labels(keep: frozenset[str] | None) -> list[str] | None:
    """The MODFLOW names of the records that give the fields of `keep`, None for all.

    Parameters
    ----------
    keep : frozenset[str] | None
        Names of the fields to read, None for all.

    Returns
    -------
    list[str] | None
        MODFLOW record names of these fields, None for all.
    """
    if keep is None:
        return None
    labels = [label for label, name in COMPONENTS.items() if name in keep]
    labels += [FACE_FLOW] * ("connection_flow" in keep) + [SATURATION] * (
        "saturated_fraction" in keep
    )
    return labels + [SPECIFIC_DISCHARGE] * bool(keep & set(SPECIFIC_DISCHARGE_FIELDS))


def _step(shape, kstp, kper, dt, time, head, flows: dict[str, np.ndarray]) -> Step:
    """A `Step` from the flat arrays of MODFLOW 6, under the names of `FIELDS`.

    Parameters
    ----------
    shape : tuple[int, int]
        Shape (nlay, n) of a field.
    kstp : int
        Time step in the period, from 0.
    kper : int
        Stress period, from 0.
    dt : float
        Length of the step, in s.
    time : float
        End of the step, in s since the start of the run.
    head : np.ndarray | None
        Head of each cell in m, flat or shaped, None when not read.
    flows : dict[str, np.ndarray]
        Flat arrays of MODFLOW 6 by record name.

    Returns
    -------
    Step
        The step, with arrays in the shape of the column.
    """
    others = {}
    if FACE_FLOW in flows:
        others["connection_flow"] = flows[FACE_FLOW]
    if LAKE_ROWS in flows:
        others[LAKE_CONNECTION_FLOW] = flows[LAKE_ROWS]
    if SATURATION in flows:
        others["saturated_fraction"] = flows[SATURATION].reshape(shape)
    if SPECIFIC_DISCHARGE in flows:
        axes = flows[SPECIFIC_DISCHARGE].reshape(3, *shape)
        others |= dict(zip(SPECIFIC_DISCHARGE_FIELDS, axes, strict=True))
    terms: dict[str, np.ndarray] = {}
    for label, flow in flows.items():
        if label not in NOT_A_TERM:
            name = component(label)
            terms[name] = terms.get(name, 0.0) + flow.reshape(shape)
    head = None if head is None else head.reshape(shape)
    return Step(kstp, kper, dt, time, head, terms, others)


# --- libmf6 in a process of its own ---------------------------------------------------------


class _TimeLimit:
    """Calls `end` once the solver has run `seconds`; the clock stops while it waits for an answer."""

    def __init__(self, seconds: float | None, end) -> None:
        """Set the seconds the solver may run.

        Parameters
        ----------
        seconds : float | None
            Seconds of solver time allowed, None for no limit.
        end : Callable
            Function called once the seconds are over.
        """
        self.left = seconds
        self.passed = threading.Event()
        self._end = end
        self._timer: threading.Timer | None = None
        self._started = 0.0

    def start(self) -> None:
        """Start or resume the clock."""
        if self.left is None:
            return
        self._started = monotonic()
        self._timer = threading.Timer(max(self.left, 0.0), self._late)
        self._timer.daemon = True
        self._timer.start()

    def pause(self) -> None:
        """Stop the clock and keep the seconds that are left."""
        if self._timer is not None:
            self._timer.cancel()
            self.left -= monotonic() - self._started
            self._timer = None

    def _late(self) -> None:
        """Record that the time is over and call `end`."""
        self.passed.set()
        self._end()


def library_steps(
    folder: Path,
    model_name: str,
    shape: tuple[int, int],
    call: Call,
    limit_s: float | None = None,
    keep: frozenset[str] | None = None,
    with_head: bool = False,
    bands: list[dict] = (),
    forcing=None,
    periods: int | None = None,
) -> Iterator[Step]:
    """Run the simulation of `folder` through libmf6 and yield each step as it ends.

    `keep` names the fields to read, None reads them all. The process ends with the
    generator: when it is closed, when the call is stopped, or after `limit_s` seconds.
    `bands` are the lakes whose runoff is set at each step, see `libmf6_process.steps`.
    `forcing` is a `forcing.Forcing`: before each step the child sends the head and
    the stages of the previous step, `forcing.ask` answers with the values to write, and
    `forcing.note` records the step once it is solved. `periods` is their number, to say how far it is.

    Parameters
    ----------
    folder : Path
        Folder that holds the simulation.
    model_name : str
        Name of the flow model in the simulation. From `Sim.native`.
    shape : tuple[int, int]
        Shape (nlay, n) of the column. From `Column.botm`.
    call : Call
        Stop flag of this run. From `Sim.call`.
    limit_s : float | None, optional
        Seconds the solver may run, None for no limit. From `solvers.time_limit`.
    keep : frozenset[str] | None, optional
        Names of the fields to read, None for all.
    with_head : bool, optional
        True reads the head of each step.
    bands : list[dict], optional
        Lakes whose runoff is set at each step, from `solvers.modflow6.lakes.lake_bands`.
    forcing : Forcing | None, optional
        Forcings set by a function during the run, None without one. Set in
        `solvers.modflow6.coupled_transport.play_both` or `solvers.modflow6.flow.run`.
    periods : int | None, optional
        Number of stress periods, for the progress count, None to count nothing. From
        `TimeAxis.ends`.

    Yields
    ------
    Step
        One `Step` per time step, as it ends.

    Raises
    ------
    SolverError
        When the library is missing or of another version, the solve diverges, runs over `limit_s`
        or stops with an error.
    """
    library = bin_dir() / binary_name("libmf6", library=True)
    if not library.is_file():
        raise SolverError(
            f"the MODFLOW 6 library {library} is missing, run `hmp install-binaries`",
            code="E403",
        )
    band_file = None
    if bands:  # a file: daily series are too long for a command line
        band_file = str(folder / "lake_bands.json")
        Path(band_file).write_text(json.dumps(bands), encoding="utf-8")
    job = {
        "library": str(library),
        "version": MODFLOW_VERSION,
        "folder": str(folder),
        "model": model_name,
        "labels": _labels(keep),
        "with_head": with_head,
        "bands": band_file,
        "forcing": forcing is not None,
    }
    errors = folder / "libmf6.stderr"
    with errors.open("wb") as stderr:
        process = subprocess.Popen(
            # -P keeps the folder of the script, which holds our solvers, out of its imports
            [sys.executable, "-P", libmf6_process.__file__, json.dumps(job)],
            cwd=folder,
            stdout=subprocess.PIPE,
            stderr=stderr,
            stdin=subprocess.PIPE if forcing is not None else None,
            **group_options(),
        )
    limit = _TimeLimit(limit_s, lambda: kill_process_tree(process.pid))
    limit.start()
    if periods is not None:
        count(0, periods, f"0 of {periods} periods")
    try:
        while True:
            try:
                message = pickle.load(process.stdout)
            except (EOFError, pickle.UnpicklingError):  # the process ended, its code says how
                break
            if forcing is not None and message[0] == "ask":  # a step request of a forcing function
                _, time, dt, period, head, stages = message
                limit.pause()  # the time of the user's function is not the solver's
                answer = forcing.ask(time, dt, period, head, stages)
                limit.start()
                try:
                    pickle.dump(answer, process.stdin, protocol=pickle.HIGHEST_PROTOCOL)
                    process.stdin.flush()
                except (BrokenPipeError, OSError):
                    break  # the child is gone, its exit code says why
                continue
            step = _step(shape, *message)
            if forcing is not None:
                forcing.note(step.dt)
            yield step
            check_stop(call)
            if periods is not None:
                count(step.kper + 1, periods, f"{step.kper + 1} of {periods} periods")
        code = process.wait()
    finally:
        limit.pause()
        if process.poll() is None:
            kill_process_tree(process.pid)
            process.wait()
        process.stdout.close()
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:  # the child is gone, the pipe is broken already
                pass
    if limit.passed.is_set():
        raise SolverError(
            f"MODFLOW 6 ran over {limit_s} s, raise [solver] time_limit or the seconds of the call",
            code="E402",
        )
    if code == libmf6_process.UNTRIED:
        raise SolverError(
            f"{library} is MODFLOW 6 {_tail(errors)}, HydroModPy reads the memory of {MODFLOW_VERSION}; "
            'run `hmp install-binaries`, or set [solver] runner = "subprocess"',
            code="E403",
        )
    if code == libmf6_process.DIVERGED:
        raise SolverError(
            f"MODFLOW 6 found {_tail(errors)}; read the listing in {folder}", code="E401"
        )
    if code != 0:
        raise SolverError(
            f"MODFLOW 6 stopped with code {code} in {folder}: "
            f"{_tail(folder / 'mfsim.stdout')} {_tail(errors)}",
            code="E405" if code == INPUT_STOP else "E403",
        )


def steps(
    sim: Sim, folder: Path, keep: frozenset[str] | None, with_head: bool, session=None
) -> Iterator[Step]:
    """Give the steps libmf6 plays in the folder of a simulation.

    The folder holds the simulation of `sim`, alone or with a transport.

    `session` is the `forcing.Forcing` of a run with a forcing function, None without one.

    Parameters
    ----------
    sim : Sim
        Built run.
    folder : Path
        Folder that holds the simulation, alone or with a transport. From `Sim.folder`.
    keep : frozenset[str] | None
        Names of the fields to read, None for all.
    with_head : bool
        True reads the head of each step.
    session : Forcing | None, optional
        Forcings of a run with a forcing function, None without one. Set in
        `solvers.modflow6.coupled_transport.play_both` or `solvers.modflow6.flow.run`.

    Returns
    -------
    Iterator[Step]
        The steps libmf6 plays.
    """
    return library_steps(
        folder,
        sim.native["sim_name"],
        sim.model.column.botm.shape,
        sim.call,
        time_limit(sim.options, sim.call),
        keep=keep,
        with_head=with_head,
        bands=lake_bands(sim.model),
        forcing=session,
        periods=sim.model.time.ends.size,
    )


_VERSION = re.compile(r"VERSION\s+(\d+(?:\.\d+)+)")
"""The version in the banner the mf6 program prints."""


def _tail(path: Path) -> str:
    """The last lines of a text file on one line, empty when the file does not exist.

    Parameters
    ----------
    path : Path
        Text file, such as the output of MODFLOW 6. Set in
        `solvers.modflow6.run_modflow.library_steps`.

    Returns
    -------
    str
        Its last lines on one line, empty when the file does not exist.
    """
    if not path.is_file():
        return ""
    return " ".join(path.read_text(errors="replace").split("\n")[-ERROR_LINES:]).strip()


# --- the mf6 program and its budget file ----------------------------------------------------


def binary_steps(
    folder: Path,
    name: str,
    exe: Path,
    shape: tuple[int, int],
    call: Call,
    limit_s: float | None = None,
    keep: frozenset[str] | None = None,
    with_head: bool = False,
) -> Iterator[Step]:
    """Run the mf6 program in `folder`, then yield the steps of its budget file.

    The head of a step is None when MODFLOW 6 did not save it.

    Parameters
    ----------
    folder : Path
        Folder that holds the simulation. From `Sim.folder`.
    name : str
        Name of the run, the stem of the head and budget files. From `Sim.native`.
    exe : Path
        The mf6 program. Set in `solvers.modflow6.flow.run`.
    shape : tuple[int, int]
        Shape (nlay, n) of the column. From `Column.botm`.
    call : Call
        Stop flag of this run. From `Sim.call`.
    limit_s : float | None, optional
        Seconds the program may run, None for no limit. From `solvers.time_limit`.
    keep : frozenset[str] | None, optional
        Names of the fields to read, None for all.
    with_head : bool, optional
        True reads the saved heads. Set in `solvers.modflow6.flow.run`.

    Yields
    ------
    Step
        One `Step` per time step of the budget file.
    """
    import flopy

    said = execute([exe], folder, call, limit_s, "MODFLOW 6", exit_codes={INPUT_STOP: "E405"})
    version = _VERSION.search(said)
    if version is None or version[1] != MODFLOW_VERSION:
        warn(
            f"{exe} is MODFLOW 6 {'of an unknown version' if version is None else version[1]}, "
            f"HydroModPy is tried with {MODFLOW_VERSION}",
        )
    labels = _labels(keep)
    n_cells = shape[0] * shape[1]
    saved = {}
    if with_head:
        head, _, stamps = saved_heads(folder / f"{name}.hds", *shape)
        saved = dict(zip(stamps, np.where(np.abs(head) < SENTINEL, head, np.nan), strict=True))
    budget = flopy.utils.CellBudgetFile(folder / f"{name}.cbc", precision="double")
    try:
        records = [text.decode().strip() for text in budget.get_unique_record_names()]
        start = 0.0
        for stamp, time in zip(budget.get_kstpkper(), budget.get_times(), strict=True):
            flows = {}
            for label in records:
                if labels is None or label in labels or label == "LAK":
                    found = budget.get_data(kstpkper=stamp, text=label)
                    grids = [_flat(record, label, n_cells) for record in found]
                    # a package without a row in this period has no record
                    flows[label] = np.sum(grids, axis=0) if grids else np.zeros(n_cells)
                    if label == "LAK":
                        flows[LAKE_ROWS] = found[0]["q"].astype(float)  # one row per connection
            kstp, kper = (int(k) for k in stamp)
            yield _step(shape, kstp, kper, time - start, time, saved.get((kstp, kper)), flows)
            start = time
    finally:
        budget.close()


def _flat(record: np.ndarray, label: str, n_cells: int) -> np.ndarray:
    """A budget record as one value per cell; a dense record is flat already.

    Parameters
    ----------
    record : np.ndarray
        One record of the budget file, a dense array or a list of rows. Set in
        `solvers.modflow6.run_modflow.binary_steps`.
    label : str
        Name of the record in MODFLOW 6. Set in `solvers.modflow6.run_modflow.binary_steps`.
    n_cells : int
        Number of cells over all layers. Set in `solvers.modflow6.run_modflow.binary_steps`.

    Returns
    -------
    np.ndarray
        One value per cell, (n_cells,), or (3, n_cells) for the specific discharge.
    """
    if record.dtype.names is None:
        return np.asarray(record, dtype=float).reshape(-1)
    cells = record["node"] - 1
    columns = {SATURATION: ("sat",), SPECIFIC_DISCHARGE: ("qx", "qy", "qz")}.get(label, ("q",))
    grids = [np.bincount(cells, record[c], minlength=n_cells) for c in columns]
    return grids[0] if len(grids) == 1 else np.stack(grids)


# --- where MODFLOW 6 spent its time ---------------------------------------------------------

_PROFILE_ROW = re.compile(
    r"^[\s.]*\[\s*[\d.]+%\]\s+(?P<name>.*?)\s*:\s+(?P<seconds>[\d.]+)s\s+\((?P<calls>\d+)x\)"
)
"""A row such as `....[ 29.71%] Solve: 0.004177s (1x)`; four dots per level."""


def profile_tree(listing: Path) -> list[tuple[str, float, int]]:
    """The timing tree at the end of `mfsim.lst`, as rows (path, seconds, calls).

    MODFLOW 6 writes it with the option `mf6_profile`; the list is empty without it.

    Parameters
    ----------
    listing : Path
        The `mfsim.lst` file of a run. Set in `solvers.modflow6.flow.run`.

    Returns
    -------
    list[tuple[str, float, int]]
        Rows (path, seconds, calls), empty without a timing tree.
    """
    text = Path(listing).read_text(encoding="utf-8", errors="replace")
    _, _, tree = text.partition("Profiler: Call Stack")
    rows: list[tuple[str, float, int]] = []
    path: list[str] = []
    for line in tree.partition("Profiler:")[0].splitlines():
        if row := _PROFILE_ROW.match(line):
            depth = line[: line.index("[")].count(".") // 4
            path = [*path[:depth], row["name"]]
            rows.append(("/".join(path), float(row["seconds"]), int(row["calls"])))
    return rows


def add_profile(clock, tree: list[tuple[str, float, int]], prefix: str = "mf6") -> None:
    """Add the timing tree of MODFLOW 6 to the clock of the call, under the span that runs.

    Parameters
    ----------
    clock : Clock
        Clock of the call that receives the spans. From `Call.clock`.
    tree : list[tuple[str, float, int]]
        Rows (path, seconds, calls), from `solvers.modflow6.run_modflow.profile_tree`.
    prefix : str, optional
        Name put before each path.
    """
    for path, seconds, calls in tree:
        clock.add(f"{prefix}/{path}", seconds, calls)


# --- a function that sets the forcings during the run -----------------------------------------


def open_forcing(sim: Sim, function, folder: Path) -> forcing.Forcing:
    """Open a run with a forcing function: refuse what this run cannot do, start the record.

    The mf6 program cannot take a value during a run, and a forcing written as a TS6 time
    series is interpolated again by MODFLOW 6 at each step, which would erase the value the
    function sets.

    Parameters
    ----------
    sim : Sim
        Built run.
    function : Callable
        Function of one StepStart argument that gives the forcings.
    folder : Path
        Folder where the applied forcings are recorded. From `Sim.folder`.

    Returns
    -------
    forcing.Forcing
        Open forcing with its recorder.

    Raises
    ------
    SolverError
        When `function` is not callable, the runner is not "api" or a lake forcing is a TS6 series.
    """
    if not callable(function):
        raise SolverError(
            f"the forcing is a {type(function).__name__}, not a function; "
            "give a function of one StepStart argument, or None",
            code="E405",
        )
    if sim.options.runner != "api":
        raise SolverError(
            'runner = "subprocess" runs the mf6 program, which cannot take a forcing '
            'during a run; use runner = "api"',
            code="E407",
        )
    refuse_ts6_lake_forcings(sim)
    return forcing.Forcing(
        model=sim.model,
        call=sim.call,
        function=function,
        recorder=forcing.Recorder(Path(folder) / forcing.APPLIED_FORCING),
    )


def refuse_ts6_lake_forcings(sim: Sim) -> None:
    """Refuse (E407) a lake runoff or withdrawal written as a TS6 series name.

    Parameters
    ----------
    sim : Sim
        Built run.

    Raises
    ------
    SolverError
        When a lake forcing that a function can set is a TS6 series.
    """
    lak = sim.native["gwf"].get_package("LAK")
    if lak is None:
        return
    data = lak.perioddata.get_data()
    periods = data.items() if isinstance(data, dict) else [(0, data)]
    for _, rows in periods:
        for row in rows:
            if len(row) < 3 or row[1] not in forcing.LAKE_KEYWORDS.values():
                continue
            if isinstance(row[2], str):
                raise SolverError(
                    f"the {row[1]} of the lakes is a TS6 time series in this run, which "
                    "MODFLOW 6 interpolates again at each step and would erase the value "
                    'the function sets; set forcing_mode = "inline"',
                    code="E407",
                )
