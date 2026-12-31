"""The process that runs MODFLOW 6 through libmf6 and hands back every time step.

`run_modflow.library_steps` starts this file as a script. It is a process of its own for three
reasons: xmipy changes the working directory around each call, a Fortran STOP on a wrong
input ends the process that hosts the library, and a loaded libmf6 is never unloaded. So two
runs in two threads never meet, and none of this reaches the program of the user.

`update()` plays one whole time step, with the retries of the adaptive time step (ATS). The
budget of the step stays in the memory of MODFLOW 6 until the next one, so it is read there
and no budget file is written. With exposed-band runoff, the step is played by its three
calls, so the lake runoff can follow the stage. `do_time_step` holds the retries of ATS.

With a forcing function (`ask` given), the step is always played by its three calls: before
each one this process sends `("ask", time, dt, period, head, stages)` on its standard output
and waits for the values to write on its standard input. The head is the one of the previous
step (the starting head at the first one), flat on every node of the grid, NaN where
inactive; the stages are the `LAK/XNEWPAK` ones, per lake. The answer is a dict of name to
array: `recharge` and `evaporation` per cell (m/s), `wells` per well row of the WEL package
(m3/s), `lake_runoff` and `lake_withdrawal` per lake (m3/s). They are written with
`get_value_ptr` after `prepare_time_step` and before `do_time_step`, so they survive the
retries of the adaptive step: the period block is not read again inside one. A value
MODFLOW 6 holds in memory stays until the next period block is read, so the caller sends the
Model value back for everything the function did not set. The function itself runs in the
caller; this process only carries the bytes. When the caller is gone, its standard input
gives EOF and this process ends.

The script imports numpy and xmipy only, to start fast. It writes one pickle per step on its
standard output, `(kstp, kper, dt, time, head, flows)`: kstp and kper from 0, dt and time in
s, head in m on every cell of the grid (NaN where inactive) or None. `flows` has the names
and the content of the budget file of MODFLOW 6: m3/s per cell (positive enters the
aquifer), `FLOW-JA-FACE` in m3/s per connection, `DATA-SAT` the saturated fraction and
`DATA-SPDIS` the specific discharge (3, n) in m/s. `LAK-ROWS` is the flow of each lake
connection, m3/s in the order of the LAK package, read whenever the model has a lake.
Reference: Langevin et al. (2017), USGS TM 6-A55; Hughes et al. (2022) for the interface.
"""

from __future__ import annotations

import json
import os
import pickle
import re
import sys
from pathlib import Path

import numpy as np

# %% constants
DIVERGED = 3
"""Exit code when a time step did not converge."""

UNTRIED = 4
"""Exit code when the library is not the version of MODFLOW 6 these reads were tried with."""

SAME_TIME = 1.0e-9
"""Relative difference of two times that are one: a sum of many cut steps rounds its end."""


# %% the lakes
def band_runoff(bed, areas, stage: float, rate: float) -> float:
    """Runoff [m3/s] the emerged bed of one lake sheds to its pool at one step.

    `bed` [m] and `areas` [m2] are the bed elevation and the plan area of the lake in each of
    its cells. A cell is emerged when its bed stands at or above the lake `stage` [m]. The
    emerged area sheds `rate * area`, with `rate` the overland runoff of the catchment [m/s].

    Parameters
    ----------
    bed : list[float]
        Bed elevation of the lake in each of its cells, in m. Set in
        `solvers.modflow6.libmf6_process.steps`.
    areas : list[float]
        Plan area of the lake in each of these cells, in m2. Set in
        `solvers.modflow6.libmf6_process.steps`.
    stage : float
        Stage of the lake, in m. Set in `solvers.modflow6.libmf6_process.steps`.
    rate : float
        Overland runoff of the catchment, in m/s. Set in `solvers.modflow6.libmf6_process.steps`.

    Returns
    -------
    float
        Runoff of the emerged bed to the pool, in m3/s.
    """
    return float(rate) * float(np.sum(np.asarray(areas)[np.asarray(bed) >= stage]))


# %% the time steps
def steps(
    mf6, model: str, labels: list[str] | None, with_head: bool, bands: list[dict] = (), ask=None
):
    """Play the simulation and yield each time step. `labels` None reads every flow.

    `bands` has one entry per lake with exposed-band runoff: its number `lake` in the LAK
    package, the lists `bed` [m] and `area` [m2] of its cells, and per stress period the
    runoff rate `rate` [m/s] and the other lake runoff `base` [m3/s]. `ask`, when given, is
    called before each step with `("ask", time, dt, period, head, stages)` and returns the
    values to write into the library, see the module docstring.

    Parameters
    ----------
    mf6 : XmiWrapper
        Initialized libmf6. Set in `solvers.modflow6.libmf6_process.main`.
    model : str
        Name of the flow model in the library, in capitals. Set in
        `solvers.modflow6.libmf6_process.main`.
    labels : list[str] | None
        Names of the flows to read, None to read every flow.
    with_head : bool
        True to yield the head of each step, else None.
    bands : list[dict], optional
        One entry per lake with exposed-band runoff, from `solvers.modflow6.lakes.lake_bands`.
    ask : Callable | None, optional
        Function called before each step with `("ask", time, dt, period, head, stages)`, which
        returns the values to write.

    Yields
    ------
    tuple
        One `(kstp, kper, dt, time, head, flows)` per time step, dt and time in s, head in m.

    Raises
    ------
    RuntimeError
        When the library gives no flow of a package or no convergence flag.
    SystemExit
        When a time step does not converge.
    """
    known = set(mf6.get_output_var_names())

    def value(name: str) -> np.ndarray:
        """Read one variable of the flow model.

        Parameters
        ----------
        name : str
            Address of the variable inside the model.

        Returns
        -------
        np.ndarray
            Copy of the values.
        """
        return mf6.get_value(f"{model}/{name}")

    def scalar(address: str) -> float:
        """Read the first value of one variable.

        Parameters
        ----------
        address : str
            Full address of the variable in the library.

        Returns
        -------
        float
            The value.
        """
        return mf6.get_value(address)[0]

    def wanted(label: str) -> bool:
        """Tell whether a flow is to be read.

        Parameters
        ----------
        label : str
            Name of the flow in the budget file of MODFLOW 6.

        Returns
        -------
        bool
            True when `labels` is None or holds it.
        """
        return labels is None or label in labels

    # NODEUSER is empty when every cell is active: the nodes are then the cells of the grid.
    n_cells = int(value("DIS/NODESUSER")[0])
    n_nodes = int(value("DIS/NODES")[0])
    cell_of = value("DIS/NODEUSER") - 1 if n_nodes < n_cells else np.arange(n_cells)

    def on_grid(values: np.ndarray, empty: float = 0.0) -> np.ndarray:
        """Values per active node, placed on the cells of the grid.

        `X` holds one more row per lake with the IMPLICIT option, after the ones of the nodes.

        Parameters
        ----------
        values : np.ndarray
            Values per active node, the last axis over the nodes.
        empty : float, optional
            Value of the cells without a node.

        Returns
        -------
        np.ndarray
            Values on the cells of the grid.
        """
        grid = np.full((*values.shape[:-1], n_cells), empty)
        grid[..., cell_of] = values
        return grid

    def summed(package: str, name: str) -> np.ndarray:
        """The rows of a boundary package, summed per cell.

        Parameters
        ----------
        package : str
            Name of the boundary package. Set in `solvers.modflow6.libmf6_process.steps.flows`.
        name : str
            Variable of the package with one value per row, such as `SIMVALS`.

        Returns
        -------
        np.ndarray
            Sum of the rows in each cell of the grid.
        """
        count = int(value(f"{package}/NBOUND")[0])
        nodes = value(f"{package}/NODELIST")[:count]
        rows = value(f"{package}/{name}")[:count]
        bound = nodes > 0  # a lake or a reach without aquifer cell has node 0
        return np.bincount(cell_of[nodes[bound] - 1], rows[bound], minlength=n_cells)

    # the kind (DRN, CHD, ...) of each boundary package, by its name
    packages = {
        name.split("/")[1]: str(value(f"{name.split('/')[1]}/PACKAGE_TYPE")[0]).strip().upper()
        for name in sorted(known)
        if name.startswith(f"{model}/") and name.endswith("/NBOUND")
    }
    packages.pop("CSUB", None)  # MODFLOW 6 holds an empty one in every model
    for package in packages:  # its flow would be missing from the water balance, without a word
        if f"{model}/{package}/SIMVALS" not in known:
            raise RuntimeError(f"libmf6 gives no flow (SIMVALS) for the package {package}")

    has_storage = f"{model}/STO/SS" in known
    stages_address = f"{model}/LAK/XNEWPAK" if f"{model}/LAK/XNEWPAK" in known else None

    def write_answer(answer: dict) -> None:
        """Write the forcings of one step into the memory of MODFLOW 6.

        Parameters
        ----------
        answer : dict
            Values to write, by forcing name. Set in `solvers.modflow6.libmf6_process.steps`.
        """
        for name, values in answer.items():
            mf6.get_value_ptr(f"{model}/{address[name]}")[:] = values

    # where MODFLOW 6 holds each forcing a function may set
    address = {
        "recharge": "RCHA/RECHARGE",
        "evaporation": "EVTA/RATE",
        "lake_runoff": "LAK/RUNOFF",
        "lake_withdrawal": "LAK/WITHDRAWAL",
    }
    for package, kind in packages.items():
        if kind == "WEL":  # all the wells are in one package, whose name MODFLOW 6 numbers
            address["wells"] = f"{package}/Q"

    def flows() -> dict[str, np.ndarray]:
        """Read the wanted flows of the step just solved.

        Returns
        -------
        dict[str, np.ndarray]
            Flows by their name in the budget file, in m3/s per cell or connection, `DATA-SAT` a
            fraction and `DATA-SPDIS` in m/s.
        """
        out: dict[str, np.ndarray] = {}
        for package, kind in packages.items():
            if wanted(kind):
                out[kind] = out.get(kind, 0.0) + summed(package, "SIMVALS")
            if kind == "DRN" and wanted("DRN-TO-MVR") and value(f"{package}/IMOVER")[0]:
                out["DRN-TO-MVR"] = summed(package, "SIMTOMVR")
            if kind == "LAK":
                out["LAK-ROWS"] = value(f"{package}/SIMVALS")[: int(value(f"{package}/NBOUND")[0])]
        for label, name in (("STO-SS", "STO/STRGSS"), ("STO-SY", "STO/STRGSY")):
            if wanted(label) and has_storage:
                out[label] = on_grid(value(name))
        if wanted("FLOW-JA-FACE"):
            out["FLOW-JA-FACE"] = value("FLOWJA")
        if wanted("DATA-SAT") and value("NPF/ISAVSAT")[0]:
            out["DATA-SAT"] = on_grid(value("NPF/SAT"))
        if wanted("DATA-SPDIS") and value("NPF/ISAVSPDIS")[0]:
            out["DATA-SPDIS"] = on_grid(value("NPF/SPDIS").T)
        return out

    end = mf6.get_end_time()
    solutions = [name for name in known if re.fullmatch(r"SLN_\d+/ICNVG", name)]
    if not solutions:  # without it a step that failed would pass for a solved one
        raise RuntimeError("libmf6 has no SLN_1/ICNVG, the convergence of a step cannot be read")
    while mf6.get_current_time() < end * (1.0 - SAME_TIME):
        if ask is None and not bands:
            mf6.update()
        else:
            # The calls of update(), with the forcing and the lake runoff set in between.
            # The head and the stage are the ones of the previous step (explicit, one step late).
            time = mf6.get_current_time()
            mf6.prepare_time_step(mf6.get_time_step())
            dt = float(scalar("TDIS/DELT"))
            period = int(scalar("TDIS/KPER")) - 1
            if ask is not None:
                head = on_grid(value("X")[: cell_of.size], np.nan)
                stages = (
                    mf6.get_value(stages_address) if stages_address is not None else np.zeros(0)
                )
                write_answer(ask(("ask", time, dt, period, head, stages)))
            if bands:
                stage = mf6.get_value_ptr(stages_address)
                runoff = mf6.get_value_ptr(f"{model}/LAK/RUNOFF")
                for band in bands:
                    lake = band["lake"]
                    runoff[lake] = band["base"][period] + band_runoff(
                        band["bed"], band["area"], stage[lake], band["rate"][period]
                    )
            mf6.do_time_step()
            if all(scalar(name) for name in solutions):  # else it raises instead of saying so
                mf6.finalize_time_step()
        kstp, kper = int(scalar("TDIS/KSTP")) - 1, int(scalar("TDIS/KPER")) - 1
        time = float(scalar("TDIS/TOTIM"))
        if any(scalar(name) == 0 for name in solutions):
            print(f"no convergence in period {kper + 1}, step {kstp + 1}, at {time} s")
            mf6.finalize()  # closes the listing
            raise SystemExit(DIVERGED)
        head = on_grid(value("X")[: cell_of.size], np.nan) if with_head else None
        yield kstp, kper, float(scalar("TDIS/DELT")), time, head, flows()


# %% the process
def main(job: dict) -> None:
    """Run the simulation of `job` and write its steps on the standard output.

    Parameters
    ----------
    job : dict
        Description of the run: library, folder, model, version, labels, `with_head`, `bands` file
        and `forcing` flag.

    Raises
    ------
    SystemExit
        When the library version is not the expected one, a step does not converge or the caller
        closed the pipe.
    """
    from xmipy import XmiWrapper

    # Only the pickles go to the caller: any other print of this process goes to stderr.
    results = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    mf6 = XmiWrapper(job["library"], working_directory=job["folder"])
    version = mf6.get_version().strip()
    if version != job["version"]:  # the names of its variables change between versions
        print(version)
        raise SystemExit(UNTRIED)
    mf6.initialize()
    bands = []
    if job["bands"] is not None:
        bands = json.loads(Path(job["bands"]).read_text(encoding="utf-8"))
    ask = None
    if job["forcing"]:
        stdin = sys.stdin.buffer

        def ask(message: tuple):
            """Send one step request to the caller and wait for the values to write.

            Parameters
            ----------
            message : tuple
                Request `("ask", time, dt, period, head, stages)` of one step.

            Returns
            -------
            dict
                Values to write into the library, read from the caller.
            """
            pickle.dump(message, results, protocol=pickle.HIGHEST_PROTOCOL)
            results.flush()
            return pickle.load(stdin)  # EOF when the caller is gone: end this process

    try:
        for step in steps(mf6, job["model"].upper(), job["labels"], job["with_head"], bands, ask):
            pickle.dump(step, results, protocol=pickle.HIGHEST_PROTOCOL)
            results.flush()
    except (EOFError, BrokenPipeError):
        raise SystemExit(0) from None  # the caller closed the pipe: nothing more to do
    mf6.finalize()


if __name__ == "__main__":
    main(json.loads(sys.argv[1]))
