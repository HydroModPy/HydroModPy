"""Play the validation cases and print their errors against their limits.

    python -m validation_cases.run_cases                          # everything
    python -m validation_cases.run_cases --case dupuit_fixed_head_1d --label modflow6
    python -m validation_cases.run_cases --jobs 8 --write         # and update results.json

`results.json` is what the validation page of the documentation reads. The exit code is 1 when a
case passes a limit, 0 otherwise. A solver this machine lacks is skipped and named. `--write` keeps
the rows of the pairs that were not played.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import shutil
import sys
import uuid
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

from hydromodpy.errors import HmpError
from hydromodpy.platform import bin_dir, binary_name, binary_version
from validation_cases.cases import CASES
from validation_cases.grid import Variant, binaries_of, play, variants

RESULTS = Path(__file__).with_name("results.json")

CURVE_POINTS = 60
"""Most points of a curve kept in results.json: enough for a figure as wide as a page."""


def main(arguments: list[str] | None = None) -> int:
    """Play the cases the arguments ask for and return the exit code."""
    labels = sorted({label for case in CASES.values() for label in case.limits})
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument("--case", nargs="*", choices=sorted(CASES), help="the cases, default all")
    parser.add_argument(
        "--label", nargs="*", choices=labels, help="the solver columns, default all"
    )
    parser.add_argument("--jobs", type=int, default=1, help="cases played at the same time")
    parser.add_argument("--no-order", action="store_true", help="play the cell size h alone")
    parser.add_argument("--folder", type=Path, default=Path.home() / ".cache" / "hmp-validation")
    parser.add_argument("--write", action="store_true", help="write results.json")
    asked = parser.parse_args(arguments)

    folder = asked.folder / uuid.uuid4().hex[:8]
    pairs = [
        (case_id, variant, folder / f"{case_id}__{variant.label}", not asked.no_order)
        for case_id in asked.case or sorted(CASES)
        for variant in variants(CASES[case_id])
        if not asked.label or variant.label in asked.label
    ]
    rows = []
    # numpy reads the number of threads when it loads, so each worker is a new Python
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    fresh = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(asked.jobs, mp_context=fresh) as pool:
        for row in pool.map(play_one, pairs):
            print(sentence(row), flush=True)
            rows.append(row)
    shutil.rmtree(folder, ignore_errors=True)
    if asked.write:
        write(rows)
    failed = [row for row in rows if row.get("faults")]
    print(f"{len(rows)} played or skipped, {len(failed)} failed")
    return 1 if failed else 0


def play_one(pair: tuple[str, Variant, Path, bool]) -> dict:
    """Play one case on one solver, and remove what it wrote. An error of the solver is a fault."""
    case_id, variant, folder, order = pair
    head = {"case": case_id, "label": variant.label}
    if variant.missing:
        return head | {"skipped": variant.missing}
    try:
        return play(CASES[case_id], variant, folder, order)
    except HmpError as error:
        return head | {"faults": [str(error)]}
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def sentence(row: dict) -> str:
    """One line per case: its errors, its order and what failed."""
    name = f"{row['case']} on {row['label']}"
    if "skipped" in row:
        return f"skip {name}: {row['skipped']}"
    state = "FAIL" if row["faults"] else "ok  "
    if "errors" not in row:
        return f"{state} {name}: {row['faults'][0]}"
    errors = ", ".join(f"{k} {v:.3g}" for k, v in row["errors"].items())
    order = "" if row["order"] is None else f", order {row['order']:.2f}"
    faults = "".join(f"\n       {fault}" for fault in row["faults"])
    return f"{state} {name}: {errors}{order} ({row['seconds']:.0f} s){faults}"


def write(rows: list[dict]) -> None:
    """Put the played rows in results.json, over the ones of the same case and solver.

    A case that raised is kept with its fault, so the page never shows the result of an older run.
    """
    old = json.loads(RESULTS.read_text(encoding="utf-8"))["rows"] if RESULTS.is_file() else []
    kept = {(row["case"], row["label"]): row for row in old if row["label"] in limits_of(row)}
    for row in rows:
        if "skipped" not in row:
            kept[row["case"], row["label"]] = shortened(row) if "errors" in row else row
    lines = ",\n".join(json.dumps(kept[key]) for key in sorted(kept))  # one row, one line of a diff
    RESULTS.write_text(f'{{"rows": [\n{lines}\n]}}\n', encoding="utf-8")


def limits_of(row: dict) -> dict:
    """The limits of the case of a row by solver, empty for a case that is gone."""
    return CASES[row["case"]].limits if row["case"] in CASES else {}


def shortened(row: dict) -> dict:
    """A row with four digits per number, a short curve and the version of its programs."""
    points = len(row["curve"]["x"])
    kept = np.unique(np.linspace(0, points - 1, min(points, CURVE_POINTS)).astype(int))
    curve = {
        key: values if key == "axes" else [float(f"{values[i]:.6g}") for i in kept]
        for key, values in row["curve"].items()
    }
    rounded = {
        key: {k: float(f"{v:.4g}") for k, v in row[key].items()}
        for key in ("errors", "errors_h2")
        if row[key] is not None
    }
    order = None if row["order"] is None else round(row["order"], 2)
    programs = {
        stem: binary_version(bin_dir() / binary_name(stem))
        for stem in binaries_of(row["solver"], CASES[row["case"]])
        if not stem.startswith("lib")
    }
    return {
        **row,
        **rounded,
        "order": order,
        "curve": curve,
        "programs": programs,
        "seconds": round(row["seconds"]),
    }


if __name__ == "__main__":
    sys.exit(main())
