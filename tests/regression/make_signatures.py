"""Print the signatures a fresh play of each project gives beside the frozen ones, and write them
only with `--write`.

    python -m tests.regression.make_signatures            # print, write nothing
    python -m tests.regression.make_signatures --write    # refresh signatures.json

A number the fresh run moves beyond its tolerance takes the value of the run and `from` becomes
`target`, keeping the note of the entry; a number within the tolerance keeps the frozen value and
its origin (the v2 at 74654eb1d). Set HMP_TEST_SCRATCH_ROOT to play in another scratch folder.
"""

from __future__ import annotations

import argparse
import os
import uuid
from pathlib import Path

from tests.regression.signature import (
    CASES,
    dump,
    kind_of,
    load,
    play,
    signature_of_run,
    tolerance_of,
    unit_of,
)


def scratch_root() -> Path:
    root = Path(
        os.environ.get("HMP_TEST_SCRATCH_ROOT", Path.home() / ".cache" / "hmp-test-scratch")
    )
    folder = root / f"make-signatures-{uuid.uuid4().hex[:12]}"
    folder.mkdir(parents=True)
    return folder


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true", help="write signatures.json")
    asked = parser.parse_args()
    frozen = load()
    scratch = scratch_root()
    for name in sorted(CASES):
        run = play(name, scratch)
        found = signature_of_run(run)
        project = frozen["projects"][name]
        print(f"== {name}  ({CASES[name]['oracle_case']})")
        for number, entry in sorted(project["numbers"].items()):
            old = entry["value"]
            new = found.get(number)
            if new is None:
                print(f"  {number:28s} frozen {old:.10g} {entry['unit']}, the run gives none")
                continue
            tol, _ = tolerance_of(number, old, project)
            moved = new != old if kind_of(number) == "count" else abs(new - old) > tol
            mark = "MOVED" if moved else "ok"
            print(
                f"  {number:28s} frozen {old:.10g} {entry['unit']}, run {new:.10g}  [{mark}]"
                f"  from={entry['from']}"
            )
            if asked.write and moved:
                entry["value"] = new
                entry["from"] = "target"
        extra = sorted(set(found) - set(project["numbers"]))
        for number in extra:
            print(f"  {number:28s} new number {found[number]:.10g} {unit_of(number)}")
            if asked.write:
                project["numbers"][number] = {
                    "value": found[number],
                    "unit": unit_of(number),
                    "from": "target",
                }
        missing = sorted(set(project["numbers"]) - set(found))
        if asked.write:
            for number in missing:
                del project["numbers"][number]
    if asked.write:
        dump(frozen)
        print(f"wrote {len(frozen['projects'])} projects")
    else:
        print("nothing written, rerun with --write to refresh signatures.json")


if __name__ == "__main__":
    main()
