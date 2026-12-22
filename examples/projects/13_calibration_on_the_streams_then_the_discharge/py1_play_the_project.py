"""Play the calibration written in project.toml, and read what it found.

    python py1_play_the_project.py

It is what `hmp calibrate project.toml --parallel 4` does. Asked twice, it gives the session back
without solving anything.
"""

# %% Setup

from pathlib import Path

import hydromodpy as hmp

HERE = Path(__file__).resolve().parent


def main() -> None:
    project = hmp.config.load(HERE / "project.toml")

    # %% The two phases, one after the other
    session = hmp.calibrate(project, parallel=4)
    print(session.status, session.values)

    # %% Every trial, with its cost and what the cost is made of
    print(session.trials()[["phase", "trial", "K", "Sy", "cost", "error"]].to_string())

    # %% The simulated and the measured discharge of one trial
    print(session.series(trial=2, phase="storage").head())

    # %% How sure each value is, and what the report warns about
    print((session.path / "report.md").read_text())


# The trials play in other processes, which import this file again.
if __name__ == "__main__":
    main()
