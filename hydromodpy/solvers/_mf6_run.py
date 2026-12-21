"""MODFLOW 6 through libmf6, one time step at a time, and the timing tree of a listing.

`run_api` drives an already written simulation folder through a private copy of
`libmf6.so` with the `modflowapi` loop. After each time step it calls `each_step`
(the lake band runoff of the lake job sets rates there), `on_step` with a read-only
view of the head, `check_stop` and the time limit. It returns the text, the times and
the stamps of the run, so `mf6.run` reads the api path and the subprocess path alike.

Rule 15, two known exceptions that stay: `xmipy` changes the working directory of the
whole process during every call it wraps (`xmipy.utils.cd` calls `os.chdir`), so a
non-api thread still sees the cwd move while an api run holds `_API_LOCK`; and the
private library copy is unlinked after the load but never unloaded (xmipy has no
dlclose), so each api run leaves one library mapping and its Fortran memory alive
until process exit. Api runs are serialised by `_API_LOCK` and each loads its own copy
of the library, copied into the run folder; every path handed to the library is
absolute.

`profile_tree` parses the "Profiler: Call Stack" tree MODFLOW 6 writes at the end of
`mfsim.lst` when the simulation runs with `profile_option="detail"`, and `add_profile`
hands that tree to the clock of the Call under `solve/mf6`.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from hydromodpy.call import Call, check_stop
from hydromodpy.errors import SolverError
from hydromodpy.solvers import StepView
from hydromodpy.solvers import _mf6_read as out

NORMAL_TERMINATION = "normal termination of simulation"
"""The banner MF6 writes to the listing only on a converged, complete solve."""

_API_LOCK = threading.Lock()
"""One api run at a time per process: xmipy chdirs to the run folder on every call it wraps."""

_TREE_ROW = re.compile(
    r"^[\s.]*\[\s*[\d.]+%\]\s+(?P<name>.*?)\s*:\s+(?P<seconds>[\d.]+)s\s+\((?P<calls>\d+)x\)"
)
"""One row of the "Profiler: Call Stack" section: `[ 29.71%] Initialize:  0.004177s (1x)`."""

_PROBE_SCRIPT = (
    "import sys\n"
    "from xmipy import XmiWrapper\n"
    "mf6 = XmiWrapper(sys.argv[1], working_directory=sys.argv[2])\n"
    "mf6.initialize()\n"
    "mf6.finalize()\n"
)
"""Child script of the initialize probe: one library load and one initialize, no HydroModPy import."""

_MF6_STOP_CODE = 2
"""Exit status of the Fortran stop libmf6 calls after an input error."""


@dataclass(frozen=True)
class ApiView:
    """The live variables of one api run, what `each_step` reads and writes."""

    mf6: object  # the XmiWrapper of the private library copy
    model: str  # name of the GWF model, as libmf6 spells it

    def address(self, var: str, pkg: str | None = None) -> str:
        """The libmf6 address of a variable of the model, or of one of its packages."""
        if pkg is None:
            return str(self.mf6.get_var_address(var, self.model))
        return str(self.mf6.get_var_address(var, self.model, pkg))

    def get_value(self, addr: str) -> np.ndarray:
        """A copy of the raw solver variable at `addr`."""
        return np.asarray(self.mf6.get_value(addr))

    def set_value(self, addr: str, values) -> None:
        """Set the raw solver variable at `addr` (C-contiguous float64)."""
        array = np.ascontiguousarray(np.asarray(values, dtype=np.float64)).ravel()
        self.mf6.set_value(addr, array)

    def get_value_ptr(self, addr: str) -> np.ndarray:
        """The live pointer to the raw solver variable at `addr`."""
        return self.mf6.get_value_ptr(addr)


def profile_tree(listing: Path) -> list[tuple[str, float, int]]:
    """The timing tree MODFLOW 6 writes in mfsim.lst with PROFILE_OPTION (path, seconds, calls).

    The "Profiler: Call Stack" section indents each row with four dots per depth, and the
    path of a row joins the names of the rows above it. An empty list when the listing has
    no tree (the simulation did not run with a profile option).
    """
    lines = Path(listing).read_text(encoding="utf-8", errors="ignore").splitlines()
    rows: list[tuple[str, float, int]] = []
    stack: list[str] = []
    in_tree = False
    for line in lines:
        if "Profiler: Call Stack" in line:
            in_tree = True
            continue
        if not in_tree:
            continue
        if "Profiler:" in line:  # the Totals section follows, it is flat
            break
        match = _TREE_ROW.match(line)
        if match is None:
            continue
        depth = line[: line.index("[")].count(".") // 4
        stack = stack[:depth] + [match.group("name")]
        rows.append(("/".join(stack), float(match.group("seconds")), int(match.group("calls"))))
    return rows


def add_profile(clock, tree: list[tuple[str, float, int]], prefix: str = "solve/mf6") -> None:
    """Hand the tree to the clock of the Call (`clock.add`), under solve/mf6."""
    for path, seconds, calls in tree:
        clock.add(f"{prefix}/{path}", seconds, calls)


def _scalar(mf6, name: str, default: float) -> float:
    """Read one TDIS scalar from the live library; `sim.totim` is unreachable (an upstream typo)."""
    from xmipy.errors import XMIError

    try:
        addr = mf6.get_var_address(name, "TDIS")
        return float(np.asarray(mf6.get_value(addr)).ravel()[0])
    except XMIError:
        return default


def _gwf_model(folder: Path) -> str:
    """The name of the GWF model of mfsim.nam; the head variable `X` belongs to it."""
    lines = (folder / "mfsim.nam").read_text(encoding="utf-8", errors="ignore").splitlines()
    for line in lines:
        words = line.split()
        if len(words) >= 2 and words[0].lower() == "gwf6":
            return words[2] if len(words) >= 3 else Path(words[1]).stem
    raise SolverError(f"no GWF6 model in {folder / 'mfsim.nam'}", code="E405")


def _tdis_uses_ats(folder: Path) -> bool:
    """Whether the TDIS file of mfsim.nam declares an ATS6 file, which the api loop does not honor."""
    lines = (folder / "mfsim.nam").read_text(encoding="utf-8", errors="ignore").splitlines()
    tdis = None
    for line in lines:
        words = line.split()
        if len(words) >= 2 and words[0].upper() == "TDIS6":
            tdis = words[1].strip("'\"")
            break
    if tdis is None:
        return False
    try:
        tdis_lines = (folder / tdis).read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return False
    return any(
        words and words[0].upper() == "ATS6" for words in (line.split() for line in tdis_lines)
    )


def _probe_initialize(folder: Path, lib: Path) -> None:
    """Initialize the simulation once in a child interpreter, so an input error cannot end this process.

    libmf6 ends its host process on an input error (a Fortran stop exits with code 2, with no
    Python exception), so the real run is probed in a child first. The real run then initializes
    again and overwrites the probe's listing files.
    """
    stdout_file = folder / "mfsim.stdout"
    stdout_file.unlink(missing_ok=True)  # a stale file would read as this probe's error
    proc = subprocess.run(
        [sys.executable, "-I", "-c", _PROBE_SCRIPT, str(lib), str(folder)],
        capture_output=True,
        text=True,
        cwd=str(folder),
        check=False,
    )
    if proc.returncode == 0:
        return
    detail = ""
    try:
        text = stdout_file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        text = ""
    if text.strip():
        detail = f"\n{stdout_file}:\n" + "\n".join(text.strip().splitlines()[-20:])
    if proc.stderr.strip():
        detail += "\nstderr:\n" + "\n".join(proc.stderr.strip().splitlines()[-20:])
    if proc.returncode == _MF6_STOP_CODE:
        raise SolverError(
            f"MF6 stopped while reading the input of {folder} "
            f"(initialize exited with code {proc.returncode}).{detail}",
            code="E405",
        )
    raise SolverError(
        f"MF6 initialize of {folder} failed in the probe child "
        f"(exit code {proc.returncode}).{detail}",
        code="E403",
    )


def _refuse_divergence(
    mf6, sim, iterations: int, kper: int, kstp: int, totim: float, folder: Path
) -> None:
    """Raise E401 at the first time step that does not converge, like the exe path."""
    from xmipy.errors import XMIError

    for sol_id in getattr(sim, "solutions", {}) or {}:
        try:
            addr = mf6.get_var_address("ICNVG", f"SLN_{sol_id}")
            flag = int(np.asarray(mf6.get_value(addr)).ravel()[0])
        except XMIError:
            continue  # a library without the address keeps going, the listing still judges
        if flag == 0:
            raise SolverError(
                f"MF6 API solve did not converge at stress period {kper + 1}, time step "
                f"{kstp + 1} (totim={totim}) after {iterations} outer iterations. "
                f"See {folder / 'mfsim.lst'} and the model listing.",
                code="E401",
            )


def _drive(
    folder: Path,
    lib: Path,
    call: Call,
    nlay: int,
    n: int,
    on_step,
    limit_s: float | None,
    each_step,
) -> str:
    """Run the modflowapi loop on the private library copy, return the listing text."""
    import modflowapi
    from xmipy.errors import XMIError

    started = time.monotonic()
    model_name = _gwf_model(folder)
    state = {"mf6": None, "iterations": 0, "steps": 0, "finalizing": False}
    previous = 0.0

    def callback(sim, mf_step) -> None:
        nonlocal previous
        callbacks = modflowapi.Callbacks
        if state["mf6"] is None:
            state["mf6"] = sim.mf6
        if mf_step == callbacks.iteration_end:
            state["iterations"] += 1
            return
        if mf_step == callbacks.timestep_start:
            state["iterations"] = 0
        elif mf_step == callbacks.finalize:
            state["finalizing"] = True
        if mf_step != callbacks.timestep_end:
            return
        if not any(str(m.name).lower() == model_name.lower() for m in sim.models):
            return  # another solution group of the same step (a transport model, say)
        mf6 = sim.mf6
        kper = int(_scalar(mf6, "KPER", 1.0)) - 1
        kstp = int(_scalar(mf6, "KSTP", 1.0)) - 1
        totim = _scalar(mf6, "TOTIM", 0.0)
        _refuse_divergence(mf6, sim, state["iterations"], kper, kstp, totim, folder)
        api = ApiView(mf6=mf6, model=model_name)
        if each_step is not None:
            each_step(api, kper, kstp)
        if on_step is not None:
            head = np.asarray(api.get_value_ptr(api.address("X"))).reshape(nlay, n)
            head.setflags(write=False)
            on_step(
                StepView(
                    time=totim,
                    dt=totim - previous,
                    iteration=state["steps"],
                    head=head,
                    residual=None,
                    native=None,
                )
            )
            previous = totim
        state["steps"] += 1
        check_stop(call)
        if limit_s is not None and time.monotonic() - started > limit_s:
            raise SolverError(
                f"MODFLOW 6 ran over {limit_s} s, "
                "raise mf6_api_timeout_s or the seconds of the call",
                code="E402",
            )

    try:
        modflowapi.run_simulation(str(lib), str(folder), callback)
    except BaseException:
        # modflowapi never finalizes on error; finalize so the next run starts clean
        if state["mf6"] is not None and not state["finalizing"]:
            try:
                state["mf6"].finalize()
            except XMIError:
                pass
        raise
    listing = folder / "mfsim.lst"
    try:
        text = listing.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        text = ""
    if NORMAL_TERMINATION not in text.lower():
        tail = " ".join(text.strip().splitlines()[-3:]) if text.strip() else "no listing written"
        raise SolverError(
            f"MODFLOW 6 did not end normally ({tail}), read the listing in {folder}", code="E401"
        )
    return text


def run_api(
    folder: Path,
    lib: Path,
    call: Call,
    nlay: int,
    n: int,
    on_step=None,
    limit_s: float | None = None,
    each_step=None,
) -> dict:
    """Run the simulation written in `folder` through libmf6, one time step at a time.

    After each step: `each_step(api, kper, kstp)` when given (the lake band runoff of the
    lake job sets rates there), `on_step(StepView(...))` with a read-only view of the head
    (`get_value_ptr` of the GWF head), `check_stop(call)` and the time limit. Return the
    stdout text, the times and the stamps the subprocess runner returns, so `mf6.run`
    reads both alike.
    """
    folder = Path(folder).resolve()
    lib = Path(lib)
    if not (folder / "mfsim.nam").is_file():
        raise SolverError(
            f"no mfsim.nam in {folder}, the simulation must be written first (build or write(sim))",
            code="E405",
        )
    if not lib.is_file():
        raise SolverError(
            f"the MODFLOW 6 library {lib} is missing, install it in {lib.parent}", code="E403"
        )
    if _tdis_uses_ats(folder):
        raise SolverError(
            "ATS is not supported on the MF6 API path: the modflowapi loop skips the ATS step "
            "retry, so the time step would never be cut. Remove the ATS6 file from TDIS or run "
            "with the mf6 executable.",
            code="E407",
        )
    with _API_LOCK:
        private = folder / lib.name  # a private copy per run: one library has one global state
        shutil.copy2(lib, private)
        try:
            _probe_initialize(folder, private)
            text = _drive(folder, private, call, nlay, n, on_step, limit_s, each_step)
        finally:
            private.unlink(missing_ok=True)  # the loaded copy stays mapped
    hds = sorted(folder.glob("*.hds"))
    if len(hds) != 1:
        raise SolverError(
            f"expected one head file in {folder}, found {[h.name for h in hds]}", code="E405"
        )
    _, times, stamps = out.heads(hds[0], nlay, n)
    return {"stdout": text, "times": times, "stamps": stamps}
