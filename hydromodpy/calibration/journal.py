"""The folder of a session: what was looked for, every trial, what was found.

    sessions/<name>/              then <name>_v2, _v3... when what is asked changes
      session.json                the state, the phases, the values found and how sure they are
      trials.jsonl                one line per trial, written when it ends
      series/*.parquet            the simulated values of a trial beside the observed ones
      config.toml                 the project
      found/<phase>.toml          the project of a phase with the values it found, ready to run
      report.md                   the same as session.json, to be read

A session is running, completed, partial (a phase did not end by its own rule), aborted (someone
stopped it) or failed. One that did not end goes on when the same thing is asked again: the trials
that ended are read back and nothing is solved twice. A score depends on the project of the phase, the
data, the targets and the code, which the `key` of a trial holds, so a new seed, another method or more
trials also find the points already solved, in this session or in the ones before.
"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from hydromodpy.errors import CalibrationError, NotFoundError
from hydromodpy.io import file_lock, read_document, write_document
from hydromodpy.platform import death_is_proven, host_name
from hydromodpy.runs.folder import now

from .method import Score, Trial
from .parameters import rounded

# %% constants
SCHEMA, VERSION = "hydromodpy.session", "1"

Mark = tuple[tuple[str, float], ...]
"""The values of a trial, at the digits that tell two of them apart."""


# %% reading a session
def mark_of(values: Mapping[str, float]) -> Mark:
    """What recognizes a trial by its values.

    Parameters
    ----------
    values : Mapping[str, float]
        Parameter name -> value of a trial.

    Returns
    -------
    Mark
        Sorted (name, rounded value) pairs.
    """
    return tuple(sorted(rounded(values).items()))


@dataclass(frozen=True)
class Session:
    """A session folder, opened to be read.

    Parameters
    ----------
    path : Path
        Folder of the session.
    document : dict
        Content of its session.json.
    """

    path: Path
    document: dict

    @property
    def name(self) -> str:
        """The name of its folder."""
        return self.path.name

    @property
    def status(self) -> str:
        """running, completed, partial, aborted, failed, or dead when its process is gone."""
        return status_of(self.document)

    @property
    def values(self) -> dict[str, float]:
        """The value found for each parameter, SI. On several sites, see `site_values`."""
        return self.document["best"]["values"]

    @property
    def site_values(self) -> dict[str, dict[str, float]]:
        """The value of each parameter on each site, SI."""
        return {name: case["values"] for name, case in self.document["best"]["cases"].items()}

    def table(self) -> Any:
        """One row per site, a column per key of the project with the value found.

        Each value is what the project writes at its key, in the unit of its table, so
        `campaign.with_calibrated` puts it in the next sites table. `values` and `site_values` are SI.

        Returns
        -------
        Any
            DataFrame with one row per site.
        """
        import pandas as pd

        keys = self.document["keys"]
        return pd.DataFrame(
            [
                {"site": site} | {keys[name]: value for name, value in case["written"].items()}
                for site, case in self.document["best"]["cases"].items()
            ]
        )

    def trials(self) -> Any:
        """Every trial as a table: its phase, its values, its cost and what the cost is made of.

        Returns
        -------
        Any
            DataFrame with one row per trial.
        """
        import pandas as pd

        rows = []
        for line in lines_of(self.path):
            if line["trial"] is None:
                continue
            plain = {k: line[k] for k in ("phase", "site", "trial", "cost", "signed", "error")}
            parts = {
                part if len(line["cases"]) == 1 else f"{case}/{part}": value
                for case, one in line["cases"].items()
                for part, value in (one["parts"] or {}).items()
            }
            rows.append(plain | line["values"] | parts | {"seconds": line["seconds"]})
        keys = ["phase", "site", "trial"]  # a trial that failed and was played again has two lines
        table = pd.DataFrame(rows).drop_duplicates(keys, keep="last")
        order = list(dict.fromkeys(table["phase"]))
        return table.sort_values(
            keys, key=lambda c: c.map(order.index) if c.name == "phase" else c, ignore_index=True
        )

    def series(self, trial: int, phase: str | None = None, site: str | None = None) -> Any:
        """The simulated and the observed values of a trial, of the last phase by default.

        Parameters
        ----------
        trial : int
            Number of the trial.
        phase : str | None, optional
            Phase of the trial, the last one when None.
        site : str | None, optional
            Site, needed when the trial was played on several.

        Returns
        -------
        Any
            DataFrame of the series of the trial.

        Raises
        ------
        CalibrationError
            When the trial was played on several sites and `site` is None.
        NotFoundError
            When the trial has no series in this phase.
        """
        import pandas as pd

        phase = phase or self.document["phases"][-1]["name"]
        # the last line of a trial counts: a session that went on after its data changed solved again
        for line in reversed(list(lines_of(self.path))):
            if line["trial"] == trial and line["phase"] == phase:
                files = {k: one["series"] for k, one in line["cases"].items() if one["series"]}
                if site is None and len(files) > 1:
                    raise CalibrationError(
                        f"the trial {trial} was played on {', '.join(files)}, name the site",
                        code="E601",
                    )
                if files and (site or next(iter(files))) in files:
                    return pd.read_parquet(self.path / files[site or next(iter(files))])
        raise NotFoundError(f"{self.name} has no series of trial {trial} in {phase}", code="E002")

    def runs(self) -> dict[str, str]:
        """The runs that were kept: name of the run -> what it is.

        Returns
        -------
        dict[str, str]
            Name of each kept run -> what it is.
        """
        return self.document["runs"]

    def report(self) -> str:
        """What was found, in words.

        Returns
        -------
        str
            Text of report.md.
        """
        return (self.path / "report.md").read_text(encoding="utf-8")


def open_session(path: Path | str) -> Session:
    """A session from its folder.

    Parameters
    ----------
    path : Path | str
        Folder of a session.

    Returns
    -------
    Session
        The session.

    Raises
    ------
    NotFoundError
        When the folder holds no session.json.
    """
    path = Path(path)
    try:
        return Session(path, read_document(path / "session.json", SCHEMA))
    except FileNotFoundError:
        raise NotFoundError(
            f"{path} holds no session.json, name a session folder", code="E002"
        ) from None


def status_of(document: Mapping[str, Any]) -> str:
    """The status of a session document, `dead` when it runs on a process that is gone.

    Parameters
    ----------
    document : Mapping[str, Any]
        Content of a session.json, from `io.read_document`.

    Returns
    -------
    str
        Status of the session.
    """
    if document["status"] != "running":
        return document["status"]
    return "dead" if death_is_proven(document["host"], document["pid"]) else "running"


def lines_of(path: Path) -> Iterator[dict]:
    """The lines of trials.jsonl. A last line cut by a crash is no trial.

    Parameters
    ----------
    path : Path
        Folder of a session.

    Yields
    ------
    dict
        One dict per line of trials.jsonl.
    """
    file = Path(path) / "trials.jsonl"
    if not file.is_file():
        return
    for text in file.read_text(encoding="utf-8").splitlines():
        try:
            yield json.loads(text)
        except json.JSONDecodeError:
            continue


def sessions_named(root: Path, name: str) -> list[Path]:
    """The sessions of a name, the oldest first.

    Parameters
    ----------
    root : Path
        Project folder that holds `sessions/`.
    name : str
        Name of the sessions, without the version suffix. Set in
        `calibration.journal.Journal.__init__` or `pipeline.calibrate.calibrate`.

    Returns
    -------
    list[Path]
        Folders of the sessions that hold a session.json.
    """
    pattern = re.compile(re.escape(name) + r"(?:_v(\d+))?")
    found = []
    for path in (Path(root) / "sessions").glob(f"{name}*"):
        match = pattern.fullmatch(path.name)
        if match and (path / "session.json").is_file():
            found.append((int(match.group(1) or 1), path))
    return [path for _, path in sorted(found)]


# %% writing a session
class Journal:
    """A session folder, open for writing by this process."""

    def __init__(self, path: Path, document: dict, *, from_nothing: bool = False) -> None:
        """Read the trials of this session and of the former ones of its name.

        Parameters
        ----------
        path : Path
            Folder of the session.
        document : dict
            Entries of its session.json.
        from_nothing : bool, optional
            Read only this folder, so no former point is known.
        """
        self.path, self.document = path, document
        self._lock = threading.Lock()  # the sites of a session are searched in threads
        self._known: dict[tuple[str, Mark], tuple[Path, dict]] = {}
        self._lines: set[tuple] = set()  # the trials this folder already has
        former = sessions_named(path.parent.parent, re.sub(r"_v\d+$", "", path.name))
        for folder in [path] if from_nothing else [*former, path]:
            for line in lines_of(folder):
                self._learn(folder, line)
        self._mend()

    def _mend(self) -> None:
        """End a last line that a crash cut, so the next one starts on its own."""
        file = self.path / "trials.jsonl"
        if file.is_file() and (text := file.read_bytes()) and not text.endswith(b"\n"):
            file.write_bytes(text + b"\n")

    def holds(self, phase: str, site: str | None, trial: Trial) -> bool:
        """Whether a former attempt of this session wrote this trial.

        Parameters
        ----------
        phase : str
            Name of the phase.
        site : str | None
            Name of the site.
        trial : Trial
            Trial to look for, recognized by its number and values.

        Returns
        -------
        bool
            True when this folder has the line of this trial.
        """
        return (phase, site, trial.number, mark_of(trial.values)) in self._lines

    def _learn(self, folder: Path, line: dict) -> None:
        """Record what a line of trials.jsonl already knows.

        Parameters
        ----------
        folder : Path
            Session folder that holds the line.
        line : dict
            Line of a trial, from `calibration.journal.line_of`.
        """
        if folder == self.path:
            mark = mark_of(line["values"])
            self._lines.add((line["phase"], line["site"], line["trial"], mark))
        for case in line["cases"].values():
            if case["cost"] is not None or case["signed"] is not None:
                mark = mark_of(case["values"] | (case["changes"] or {}))
                self._known[case["key"], mark] = (folder, case)

    def known(self, key: str, values: Mapping[str, float]) -> Score | None:
        """The score of a catchment at these values, when a trial of the past gave it.

        Parameters
        ----------
        key : str
            Digest of what the score of a catchment depends on.
        values : Mapping[str, float]
            Parameter name -> value at which the catchment was played.

        Returns
        -------
        Score | None
            The past score, None when unknown.
        """
        found = self._known.get((key, mark_of(values)))
        if found is None:
            return None
        folder, case = found
        simulated = {}
        if case["series"] and (file := folder / case["series"]).is_file():
            import pandas as pd

            frame = pd.read_parquet(file)
            simulated = {
                str(name): part["simulated"].to_numpy()
                for name, part in frame.groupby("target", sort=False)
            }
        return Score(
            np.inf if case["cost"] is None else case["cost"],
            case["signed"],
            case["parts"] or {},
            simulated,
            case["log_likelihood"],
            case["sizes"] or {},
        )

    def add(self, line: dict) -> None:
        """Write a trial that ended.

        Parameters
        ----------
        line : dict
            Line of a trial, from `calibration.journal.line_of`.
        """
        with self._lock:
            with (self.path / "trials.jsonl").open("a", encoding="utf-8") as file:
                file.write(json.dumps(line, allow_nan=False) + "\n")
            self._learn(self.path, line)

    def add_series(self, name: str, observed: Mapping[str, Any], score: Score) -> str | None:
        """Write the simulated values of a trial beside the observed ones, and give the file.

        Parameters
        ----------
        name : str
            Name of the Parquet file, without its extension.
        observed : Mapping[str, Any]
            Target name -> table of its observations, with `station`, `time` and `observed`.
        score : Score
            Score of the trial, from which the simulated values are read.

        Returns
        -------
        str | None
            Path of the file relative to the session folder, None without simulated values.
        """
        import pandas as pd

        if not score.simulated:
            return None
        tables = [observed[target] for target in score.simulated]
        sizes = [len(table) for table in tables]
        # column by column: pandas joins tables without a date beside dated ones with a warning
        frame = pd.DataFrame(
            {"target": np.repeat(list(score.simulated), sizes)}
            | {
                name: np.concatenate([table[name].to_numpy() for table in tables])
                for name in ("station", "time", "observed")
            }
            | {"simulated": np.concatenate(list(score.simulated.values()))}
        )
        file = self.path / "series" / f"{name}.parquet"
        file.parent.mkdir(exist_ok=True)
        frame.to_parquet(file, index=False)
        return file.relative_to(self.path).as_posix()

    def write(self, **changes: Any) -> None:
        """Write session.json with these entries changed.

        Parameters
        ----------
        **changes : Any
            Entries of session.json to set.
        """
        with self._lock:
            self._save(changes)

    def keep_run(self, name: str, what: str) -> None:
        """Add a run to the ones the session kept. Sites searched side by side add theirs.

        Parameters
        ----------
        name : str
            Name of the run.
        what : str
            What the run is.
        """
        with self._lock:
            self._save({"runs": self.document["runs"] | {name: what}})

    def _save(self, changes: Mapping[str, Any]) -> None:
        """Update the document and write session.json.

        Parameters
        ----------
        changes : Mapping[str, Any]
            Entries of session.json to set.
        """
        self.document |= changes
        write_document(self.path / "session.json", _plain(self.document), SCHEMA, VERSION)


# %% the lines of the journal
def _plain(value: Any) -> Any:
    """A value as strict JSON writes it: an infinite or an undefined number is null.

    Parameters
    ----------
    value : Any
        Any value of a session document.

    Returns
    -------
    Any
        The value with mappings and sequences rebuilt, non-finite numbers as None.
    """
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    if isinstance(value, float | np.floating):
        return float(value) if np.isfinite(value) else None
    if isinstance(value, np.integer):
        return int(value)
    return value


def line_of(
    phase: str,
    site: str | None,
    trial: int | None,
    values: Mapping[str, float],
    score: Score | None,
    cases: Mapping[str, dict],
    *,
    error: str | None = None,
    seconds: float = 0.0,
    known: bool = False,
    why: str | None = None,
) -> dict:
    """The line of a trial in the journal. `why` says what a solve that is no trial is for.

    Parameters
    ----------
    phase : str
        Name of the phase.
    site : str | None
        Name of the site, None when the trial is on no single site.
    trial : int | None
        Number of the trial, None for a solve that is no trial. Set in
        `pipeline.search.Trials._write`.
    values : Mapping[str, float]
        Parameter name -> value of the trial.
    score : Score | None
        Score of the trial, None when it has none.
    cases : Mapping[str, dict]
        Catchment name -> its line, from `calibration.journal.case_line`.
    error : str | None, optional
        Why the trial has no score. Set in `pipeline.search.Trials._write` or
        `pipeline.search._solved`.
    seconds : float, optional
        Duration of the trial, in s. From `Trial.seconds` or set in `pipeline.search._solved`.
    known : bool, optional
        True when the score was there already and nothing was solved. From `Trial.known`.
    why : str | None, optional
        What a solve that is no trial is for.

    Returns
    -------
    dict
        The line, as plain JSON values.
    """
    return _plain(
        {
            "trial": trial,
            "phase": phase,
            "site": site,
            "why": why,
            "values": dict(values),
            "cost": None if score is None else score.cost,
            "signed": None if score is None else score.signed,
            "error": error,
            "known": known,
            "seconds": round(seconds, 3),
            "ended_at": now(),
            "cases": dict(cases),
        }
    )


def case_line(
    key: str,
    values: Mapping[str, float],
    score: Score | None,
    *,
    changes: Mapping[str, float] | None = None,
    series: str | None = None,
    error: str | None = None,
) -> dict:
    """What a line says of one catchment. `values` are the ones of this catchment.

    Parameters
    ----------
    key : str
        Digest of what the score of the catchment depends on.
    values : Mapping[str, float]
        Parameter name -> value of this catchment. From `Shared.on` or set in
        `pipeline.search.Trials._write`.
    score : Score | None
        Score of the catchment, None when it has none. Set in `pipeline.search.Trials._write` or
        `pipeline.search._solved`.
    changes : Mapping[str, float] | None, optional
        Other values applied to the catchment, None when there are none.
    series : str | None, optional
        File of the series, from `calibration.journal.Journal.add_series`.
    error : str | None, optional
        Why there is no score. Set in `pipeline.search.Trials._write` or `pipeline.search._solved`.

    Returns
    -------
    dict
        The entry of the catchment.
    """
    return {
        "key": key,
        "values": dict(values),
        "changes": dict(changes) if changes else None,
        "cost": None if score is None else score.cost,
        "signed": None if score is None else score.signed,
        "parts": None if score is None else score.parts,
        "sizes": None if score is None else score.sizes,
        "log_likelihood": None if score is None else score.log_likelihood,
        "series": series,
        "error": error,
    }


# %% opening or resuming
def open_journal(root: Path, name: str, asked: str, *, force: bool = False) -> Journal | Session:
    """The session to write in, or the completed one that already answers what is asked.

    `asked` is the digest of the question. A session that did not end with the same question goes on
    in its folder. `force` starts a new one, which solves every point again.

    Parameters
    ----------
    root : Path
        Project folder that holds `sessions/`. From `Call.root`.
    name : str
        Name of the session, without the version suffix. Set in `pipeline.calibrate.calibrate`.
    asked : str
        Digest of the question. From `pipeline.calibrate._asked`.
    force : bool, optional
        Start a new session, which solves every point again.

    Returns
    -------
    Journal | Session
        A journal to write in, or the completed session that answers the question.
    """
    # two processes that find the same stopped session would both go on in it
    with file_lock(Path(root) / ".hmp" / "sessions.lock"):
        return _opened(root, name, asked, force)


def _opened(root: Path, name: str, asked: str, force: bool) -> Journal | Session:
    """Find the session to resume or make a new one, under the lock.

    Parameters
    ----------
    root : Path
        Project folder that holds `sessions/`. From `Call.root`.
    name : str
        Name of the session, without the version suffix. Set in `pipeline.calibrate.calibrate`.
    asked : str
        Digest of the question. From `pipeline.calibrate._asked`.
    force : bool
        Start a new session, which solves every point again.

    Returns
    -------
    Journal | Session
        A journal to write in, or the completed session that answers the question.

    Raises
    ------
    CalibrationError
        When the session of this question is running.
    """
    former = sessions_named(root, name)
    for path in reversed(former):
        document = read_document(path / "session.json", SCHEMA)
        status = status_of(document)
        if document["asked"] != asked:
            continue
        if status == "running":
            raise CalibrationError(
                f"the session {path.name} is running on {document['host']} (process "
                f"{document['pid']}), wait for it or stop it with `hmp stop {path}`",
                code="E600",
            )
        if status == "completed" and not force:
            return Session(path, document)
        if not force:
            return _claimed(path, document)
    number = 1 + max((_version(path) for path in former), default=0)
    while True:
        path = Path(root) / "sessions" / (name if number == 1 else f"{name}_v{number}")
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.mkdir()
        except FileExistsError:  # a neighbour took it, or a folder without session.json is there
            number += 1
            continue
        return _claimed(
            path,
            {"session_id": str(uuid.uuid4()), "asked": asked, "started_at": now()},
            from_nothing=force,
        )


def _version(path: Path) -> int:
    """Read the version number of a session folder, 1 without a suffix.

    Parameters
    ----------
    path : Path
        Folder of a session. Set in `calibration.journal._opened`.

    Returns
    -------
    int
        The number.
    """
    match = re.search(r"_v(\d+)$", path.name)
    return int(match.group(1)) if match else 1


def _claimed(path: Path, document: dict, *, from_nothing: bool = False) -> Journal:
    """Open a journal and mark its session as running for this process.

    Parameters
    ----------
    path : Path
        Folder of the session. Set in `calibration.journal._opened`.
    document : dict
        Entries of the session, `schema` and `version` are dropped. From `io.read_document` or set
        in `calibration.journal._opened`.
    from_nothing : bool, optional
        Read no former point of the other sessions.

    Returns
    -------
    Journal
        The journal.
    """
    kept = {k: v for k, v in document.items() if k not in ("schema", "version")}
    journal = Journal(path, kept, from_nothing=from_nothing)
    journal.write(
        status="running",
        host=host_name(),
        pid=os.getpid(),
        ended_at=None,
        error=None,
    )
    return journal
