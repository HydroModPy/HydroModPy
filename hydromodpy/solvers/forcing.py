"""Change a forcing of a MODFLOW 6 run at each time step, from the state the run ends with.

The coupling is explicit: before each time step the solver sends the head of the previous
step (the starting head at the first one) and the stage of each lake to the process of the
user, which answers with the forcings of the step to come. The function runs in the process
of the user, never in the solver process; the solver writes the answer into its own memory
before the step, and the value it holds there stays until the next period block is read, so
the Model value is written back at each step for everything the function did not set.

    def recharge_that_stops_at_the_ground(step):
        depth = step.model.ground - step.head[0]
        return {"recharge": np.where(depth < 0.5, 0.0, step.model.recharge[step.period])}

    run(load("project.toml"), forcing=recharge_that_stops_at_the_ground)

The function returns a dict or None. The keys are the names below, in SI: `recharge` and
`evaporation` are rates in m/s, one number or one value per cell (n,), `wells` is a dict of
well name to m3/s (negative pumps, like `Well` of the Model), `lake_runoff` and
`lake_withdrawal` are dicts of lake id to m3/s (a withdrawal is positive out of the lake).
What the function does not return takes the value of the Model for this period again: there
is no memory from one step to the next, a function that wants some holds its own state in a
closure. The evaporation is the maximum rate of an EVT surface, not an ET that already
falls with the depth: MODFLOW 6 computes that fall from the head itself and is better at
it than an explicit coupling.

Because the function sees the head of the previous step, the forcing is one step late: the
step must stay short against the response of the aquifer (the time for the water table to
move by the head change the forcing depends on, here `Sy * 0.5 m / R`).

Every value the function set is recorded step by step in `applied_forcing.npz` of the work
folder of the solver (a zip archive with one member per step and per name), with the time and
the dt of each step really solved, after the cuts of the adaptive time step. `sim.applied_forcing` gives its path and `replay(path)` returns a
function that gives the recorded values back, so a transport played on the flow sees the
same water. A run that cannot be replayed is not reproducible.

The runs that find a steady or a cyclic start state are played without the function: the
start state is the answer of a spin-up, not of the step before.

Reference: Hughes et al. (2022), The MODFLOW Application Programming Interface for simulation
control and software interoperability, Environmental Modelling & Software 148.
"""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from hydromodpy.call import Call, check_stop
from hydromodpy.errors import SolverError
from hydromodpy.model import Model
from hydromodpy.store import mask_sentinels

# %% constants
FORCING_NAMES = ("recharge", "evaporation", "wells", "lake_runoff", "lake_withdrawal")
"""The keys a forcing function may return, in SI: rates in m/s, flows in m3/s."""

APPLIED_FORCING = "applied_forcing.npz"
"""The record of the forcings a function set, in the work folder of the solver and in the run."""

LAKE_KEYWORDS = {"lake_runoff": "runoff", "lake_withdrawal": "withdrawal"}
"""The forcing name of the function -> the LAK period keyword of the Model."""


# %% a run with a forcing function
@dataclass(frozen=True)
class StepStart:
    """What the forcing function sees at the start of one time step.

    Parameters
    ----------
    time : float
        Time elapsed since the start of the run at the start of the step, in s.
    dt : float
        Length MODFLOW plans for the step, in s, which the adaptive time step may cut.
    period : int
        Stress period, from 0.
    head : np.ndarray
        Head at the end of the previous step, the starting head at the first one, (nlay, n), in m,
        read-only, NaN where a cell is inactive or dry.
    lake_stages : dict[str, float]
        Stage of each lake by id, in m, empty without lakes.
    model : Model
        Model of the run.
    """

    time: float
    dt: float
    period: int
    head: np.ndarray
    lake_stages: dict[str, float]
    model: Model


class Recorder:
    """The forcings a function set, written as the run goes into one zip archive.

    Each step holds one member per name (`step3/recharge`, `step3/wells/w1`, ...), its `time`,
    the `planned_dt` the function saw and the `dt` really solved, so a long run holds nothing in
    memory. The archive takes its name when it is closed, and a run that fails or is stopped
    closes it too: a file under that name can always be read, by `np.load`. A killed process
    leaves only the `.part` file.
    """

    def __init__(self, path: Path) -> None:
        """Open the archive that records the forcings of a run.

        Parameters
        ----------
        path : Path
            File the archive takes its name from when it is closed.
        """
        self.path = Path(path)
        self._part = self.path.with_name(self.path.name + ".part")
        self._archive = zipfile.ZipFile(self._part, mode="w", compression=zipfile.ZIP_STORED)
        self._steps = 0

    def add(self, time: float, planned_dt: float, dt: float, values: dict) -> None:
        """Write one solved step: its start, both lengths [s] and what the function changed.

        Parameters
        ----------
        time : float
            Start of the step, in s from the start of the run.
        planned_dt : float
            Length of the step the function saw, in s.
        dt : float
            Length of the step really solved, in s.
        values : dict
            Forcings the function changed, by name, an array or a dict of name to flow.
        """
        prefix = f"step{self._steps}"
        self._write(f"{prefix}/time", np.float64(time))
        self._write(f"{prefix}/planned_dt", np.float64(planned_dt))
        self._write(f"{prefix}/dt", np.float64(dt))
        for name, value in values.items():
            if isinstance(value, dict):
                for key, flow in value.items():
                    self._write(f"{prefix}/{name}/{key}", np.float64(flow))
            else:
                self._write(f"{prefix}/{name}", np.asarray(value, dtype=float))
        self._steps += 1

    def _write(self, name: str, array: np.ndarray) -> None:
        """Write one array as a `.npy` member of the archive.

        Parameters
        ----------
        name : str
            Name of the member, without its extension. Set in `solvers.forcing.Recorder.add`.
        array : np.ndarray
            Array to write. Set in `solvers.forcing.Recorder.add`.
        """
        buffer = io.BytesIO()
        np.lib.format.write_array(buffer, np.asarray(array), allow_pickle=False)
        self._archive.writestr(f"{name}.npy", buffer.getvalue())

    def close(self) -> None:
        """Close the archive and give it its final name."""
        self._archive.close()
        self._part.replace(self.path)


@dataclass
class Forcing:
    """One run with a forcing function: the record, and the step being solved.

    `ask` is called by the solver process wrapper before each step with what the solver
    sends, and returns the values to write into the library; `note` closes the step with the
    dt really solved.

    Parameters
    ----------
    model : Model
        Model of the run.
    call : Call
        Call of the run, whose stop flag is checked at each step.
    function : object
        Forcing function of the user, which takes a `StepStart` and returns a dict or None.
    recorder : Recorder
        Record of what the function set.
    pending : list, optional
        Time, planned dt and changes of the step being solved, empty between two steps.
    """

    model: Model
    call: Call
    function: object
    recorder: Recorder
    pending: list = field(default_factory=list)

    def ask(
        self, time: float, dt: float, period: int, head: np.ndarray, stages: np.ndarray
    ) -> dict:
        """Call the function on the state the solver sends, and return what to write in it.

        The head arrives flat, one value per node of the grid; it is reshaped (nlay, n) and
        made read-only. What the function returned is validated here, in this process, and
        recorded; what it did not return takes the Model value of the period.

        Parameters
        ----------
        time : float
            Time at the start of the step since the start of the run, in s.
        dt : float
            Length planned for the step, in s.
        period : int
            Stress period, from 0.
        head : np.ndarray
            Head of every node of the grid, flat, in m.
        stages : np.ndarray
            Stage of each lake, in the order of the lakes of the Model, in m.

        Returns
        -------
        dict
            Values to write into the solver for this step.
        """
        check_stop(self.call)
        shape = self.model.column.botm.shape
        head = mask_sentinels(np.asarray(head, dtype=float).reshape(shape))
        head.setflags(write=False)
        lake_stages = {lake.id: float(stages[i]) for i, lake in enumerate(self.model.lakes)}
        step = StepStart(
            time=float(time),
            dt=float(dt),
            period=int(period),
            head=head,
            lake_stages=lake_stages,
            model=self.model,
        )
        changed = checked(self.model, self.function(step))
        self.pending = [float(time), float(dt), changed]
        check_stop(self.call)
        return applied(self.model, changed, int(period))

    def note(self, dt: float) -> None:
        """Record the step that was just solved, with the dt after the cuts of the adaptive step.

        Parameters
        ----------
        dt : float
            Length of the step just solved, in s, after the cuts of the adaptive time step.
        """
        if not self.pending:
            return
        time, planned_dt, changed = self.pending
        self.recorder.add(time, planned_dt, float(dt), changed)
        self.pending = []

    def close(self) -> None:
        """Close the record of the forcings."""
        self.recorder.close()


# %% checking what the function returns
def _rate(value, model: Model, name: str) -> np.ndarray:
    """One number or one value per cell, in m/s, as (n,): finite and not negative.

    A column with no active layer receives nothing, so its value is not read: a function that
    computes a rate from the head finds NaN there.

    Parameters
    ----------
    value : float | np.ndarray
        One rate or one rate per cell, in m/s, as the function returned it. Set in
        `solvers.forcing.checked`.
    model : Model
        Model of the run.
    name : str
        Name of the forcing, for the error message. Set in `solvers.forcing.checked`.

    Returns
    -------
    np.ndarray
        Rate of each cell, (n,), in m/s, zero on columns with no active layer.

    Raises
    ------
    SolverError
        When the shape is wrong or a rate is not finite or negative (E405).
    """
    n = model.grid.n_cells
    try:
        array = np.asarray(value, dtype=float)
    except (TypeError, ValueError):
        array = np.float64(np.nan)  # not a number: the finite check below refuses it
    if array.shape == ():
        array = np.full(n, float(array))
    if array.shape != (n,):
        raise SolverError(
            f"the {name} the function returned has the shape {array.shape}, the model has "
            f"{n} cells; give one number or one value per cell",
            code="E405",
        )
    array = np.where((np.asarray(model.column.idomain) > 0).any(axis=0), array, 0.0)
    if not np.all(np.isfinite(array)):
        raise SolverError(
            f"the {name} the function returned holds a value that is not finite, give rates in m/s",
            code="E405",
        )
    if np.any(array < 0.0):
        raise SolverError(
            f"the {name} the function returned holds a negative rate, {array.min():g} m/s; the "
            "recharge enters the aquifer and the evaporation leaves it, both positive",
            code="E405",
        )
    return array


def _flows(value, known: list[str], kind: str) -> dict[str, float]:
    """A dict of name -> m3/s, every name one the Model has, every value finite.

    Parameters
    ----------
    value : dict
        Flow by name, in m3/s, as the function returned it. Set in `solvers.forcing.checked`.
    known : list[str]
        Names the Model has. Set in `solvers.forcing._lake_flows` or `solvers.forcing.checked`.
    kind : str
        Kind of object named, such as `well` or `lake`.

    Returns
    -------
    dict[str, float]
        Flow of each name, in m3/s.

    Raises
    ------
    SolverError
        When `value` is not a dict, names an unknown object or holds a flow that is not finite.
    """
    if not isinstance(value, dict):
        raise SolverError(
            f"the {kind}s the function returned are a {type(value).__name__}, "
            f"give a dict of {kind} name to m3/s",
            code="E405",
        )
    out = {}
    for key, flow in value.items():
        if key not in known:
            raise SolverError(
                f"the function named the {kind} {key!r}, which the Model has not; "
                f"the {kind}s are {sorted(known)}",
                code="E405",
            )
        try:
            number = float(flow)
        except (TypeError, ValueError):
            number = np.nan
        if not np.isfinite(number):
            raise SolverError(
                f"the {kind} {key!r} the function returned is not a finite flow in m3/s",
                code="E405",
            )
        out[key] = number
    return out


def checked(model: Model, returned) -> dict:
    """What the function returned, validated and normalized: rates (n,), flows {name: m3/s}.

    A name the run cannot change is refused here, in the process of the user: no package of
    the Model holds it, or the exposed band of the lake owns it.

    Parameters
    ----------
    model : Model
        Model of the run.
    returned : dict | None
        What the forcing function returned. Set in `solvers.forcing.Forcing.ask`.

    Returns
    -------
    dict
        Validated forcings, rates as (n,) arrays in m/s, flows as dicts in m3/s.

    Raises
    ------
    SolverError
        When a name is not a forcing or the Model has no package for it, or a value is refused.
    """
    if returned is None:
        return {}
    if not isinstance(returned, dict):
        raise SolverError(
            f"the forcing function returned a {type(returned).__name__}, give a dict of "
            f"forcings or None; the names are {', '.join(FORCING_NAMES)}",
            code="E405",
        )
    held = {
        "recharge": model.recharge is not None,
        "evaporation": model.evaporation is not None,
        "wells": bool(model.wells),
        "lake_runoff": bool(model.lakes),
        "lake_withdrawal": bool(model.lakes),
    }
    out: dict = {}
    for name, value in returned.items():
        if name not in held:
            raise SolverError(
                f"the forcing function returned {name!r}, which is not a forcing; "
                f"the names are {', '.join(FORCING_NAMES)}",
                code="E405",
            )
        if not held[name]:
            what = {"wells": "well"}.get(name, "lake" if name in LAKE_KEYWORDS else name)
            raise SolverError(
                f"the Model has no {what}, so no package of the run holds {name}; add it to the "
                "model or do not return it",
                code="E407",
            )
        if name in ("recharge", "evaporation"):
            out[name] = _rate(value, model, name)
        elif name == "wells":
            out[name] = _flows(value, [well.name for well in model.wells], "well")
        else:
            out[name] = _lake_flows(value, model, name)
    return out


def _lake_flows(value, model: Model, name: str) -> dict[str, float]:
    """The runoff to the lakes or the withdrawal from them, m3/s, positive like in the Model.

    Parameters
    ----------
    value : dict
        Flow by lake id, in m3/s. Set in `solvers.forcing.checked`.
    model : Model
        Model of the run.
    name : str
        Name of the forcing, `lake_runoff` or `lake_withdrawal`. Set in `solvers.forcing.checked`.

    Returns
    -------
    dict[str, float]
        Flow of each lake named, in m3/s, positive like in the Model.

    Raises
    ------
    SolverError
        When a flow is negative, or a runoff is set on a lake with an exposed band.
    """
    flows = _flows(value, [lake.id for lake in model.lakes], "lake")
    negative = [lake for lake, flow in flows.items() if flow < 0.0]
    if negative:
        raise SolverError(
            f"the {name} of the lake {negative[0]!r} is negative; a runoff enters the lake and a "
            "withdrawal leaves it, both positive",
            code="E405",
        )
    banded = [lake.id for lake in model.lakes if lake.band_runoff_rate is not None]
    owned = [lake for lake in flows if lake in banded]
    if name == "lake_runoff" and owned:
        raise SolverError(
            f"the lake {owned[0]!r} has an exposed band, its runoff already follows the stage at "
            "each step; the function cannot set it",
            code="E407",
        )
    return flows


def _model_lake_flow(lake, keyword: str, period: int) -> float:
    """The value of a lake forcing of the Model at one period, 0 when it has none, m3/s.

    Parameters
    ----------
    lake : Lake
        Lake of the Model. Set in `solvers.forcing.applied`.
    keyword : str
        LAK period keyword of the forcing, such as `runoff`. Set in `solvers.forcing.applied`.
    period : int
        Stress period, from 0.

    Returns
    -------
    float
        Flow of the Model at this period, in m3/s, 0 when the lake has none.
    """
    series = lake.forcings.get(keyword)
    if series is None:
        return 0.0
    return float(np.asarray(series, dtype=float).ravel()[period])


# %% the values written into the solver
def applied(model: Model, changed: dict, period: int) -> dict:
    """The values to write into the solver at this step: what the function set, else the Model.

    A value MODFLOW 6 holds in memory stays until the next period block is read, so the
    Model value is written back at each step for everything the function did not set.

    Parameters
    ----------
    model : Model
        Model of the run.
    changed : dict
        Forcings the function set, from `solvers.forcing.checked`.
    period : int
        Stress period, from 0.

    Returns
    -------
    dict
        Value of every forcing to write at this step, what the function set, else the Model.
    """
    answer: dict[str, np.ndarray] = {}
    if model.recharge is not None:
        answer["recharge"] = changed.get(
            "recharge", np.asarray(model.recharge[period], dtype=float)
        )
    if model.evaporation is not None:
        answer["evaporation"] = changed.get(
            "evaporation", np.asarray(model.evaporation.rate[period], dtype=float)
        )
    if model.wells:
        rates = changed.get("wells", {})
        answer["wells"] = np.array(
            [
                rates.get(well.name, float(np.asarray(well.rate).ravel()[period]))
                for well in model.wells
            ]
        )
    if model.lakes:
        for name, keyword in LAKE_KEYWORDS.items():
            flows = changed.get(name, {})
            answer[name] = np.array(
                [
                    flows.get(lake.id, _model_lake_flow(lake, keyword, period))
                    for lake in model.lakes
                ]
            )
    return answer


# %% the record of a run and its replay
def _steps_of(archive) -> list[list[str]]:
    """The member names of each recorded step, in the order of the run.

    Parameters
    ----------
    archive : NpzFile
        Open record of the applied forcings. Set in `solvers.forcing.read_record` or
        `solvers.forcing.replay.recorded`.

    Returns
    -------
    list[list[str]]
        Member names of each step, in the order of the run.
    """
    steps: dict[int, list[str]] = {}
    for key in archive.files:
        steps.setdefault(int(key.partition("/")[0].removeprefix("step")), []).append(key)
    return [steps[number] for number in sorted(steps)]


def _read_step(archive, members: list[str]) -> tuple[float, float, float, dict]:
    """One recorded step: (start s, planned dt s, solved dt s, values).

    Parameters
    ----------
    archive : NpzFile
        Open record of the applied forcings. Set in `solvers.forcing.read_record` or
        `solvers.forcing.replay.recorded`.
    members : list[str]
        Member names of one step. From `solvers.forcing._steps_of` or set in
        `solvers.forcing.read_record`.

    Returns
    -------
    time : float
        Start of the step, in s.
    planned_dt : float
        Planned length of the step, in s.
    dt : float
        Solved length of the step, in s.
    values : dict
        Forcings of the step by name.
    """
    lengths, values = {}, {}
    for key in members:
        _, name, *flow = key.split("/", 2)
        if name in ("time", "planned_dt", "dt"):
            lengths[name] = float(archive[key])
        elif flow:
            values.setdefault(name, {})[flow[0]] = float(archive[key])
        else:
            values[name] = archive[key]
    return lengths["time"], lengths["planned_dt"], lengths["dt"], values


def read_record(path: Path) -> list[tuple[float, float, float, dict]]:
    """All the steps of an `applied_forcing.npz`: (start s, planned dt s, solved dt s, values).

    Parameters
    ----------
    path : Path
        File `applied_forcing.npz` of a run.

    Returns
    -------
    list[tuple[float, float, float, dict]]
        Each step as (start, planned dt, solved dt, values), times in s.
    """
    with np.load(path) as archive:
        return [_read_step(archive, members) for members in _steps_of(archive)]


def replay(path: Path):
    """A forcing function that gives the values recorded in `path` back, step after step.

    It refuses (E407) when the start or the planned length of a step is not the recorded one,
    so a replay on another time axis says so instead of applying the wrong step. The planned
    length is compared, for the adaptive time step cuts it after the function answered. The
    steps are read one at a time, and the record starts again with each run; a run that ends
    before the record gets the steps it asks for.

    Parameters
    ----------
    path : Path
        File `applied_forcing.npz` of a run. From `Sim.native` or set in `pipeline.replay.replay`.

    Returns
    -------
    Callable
        Forcing function that gives the recorded values back, step after step.

    Raises
    ------
    SolverError
        When there is no file at `path` (E406).
    """
    path = Path(path).resolve()
    if not path.is_file():
        raise SolverError(
            f"there is no record of the applied forcings at {path}, give the path of an "
            f"{APPLIED_FORCING}",
            code="E406",
        )
    archive, steps, index = None, [], 0

    def recorded(step: StepStart) -> dict:
        """Give back the recorded forcings of the next step.

        Parameters
        ----------
        step : StepStart
            State at the start of the step.

        Returns
        -------
        dict
            Recorded forcings of this step.

        Raises
        ------
        SolverError
            When the step is not the recorded one or the record holds no more steps (E407).
        """
        nonlocal archive, steps, index
        if step.time == 0.0:
            if archive is not None:
                archive.close()
            archive = np.load(path)
            steps, index = _steps_of(archive), 0
        if index >= len(steps):
            raise SolverError(
                f"the run solves more steps than {path.name} holds ({len(steps)}), replay it on "
                "the same time axis",
                code="E407",
            )
        time, dt, _, values = _read_step(archive, steps[index])
        index += 1
        if index == len(steps):
            archive.close()
        if step.time != time or step.dt != dt:
            raise SolverError(
                f"the run solves a step at {step.time:g} s of {step.dt:g} s, {path.name} "
                f"holds {time:g} s of {dt:g} s; replay the run on the same time axis",
                code="E407",
            )
        return values

    return recorded
