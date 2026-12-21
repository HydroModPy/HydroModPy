"""Read the outputs of a MODFLOW 6 flow model: heads, per-cell budget, listing balance.

Every flux keeps the sign MODFLOW gives it, positive into the aquifer. A saved head closes
its period, and the budget of the steps of a period is averaged with the step lengths as
weights, so a period read with one step keeps its values unchanged.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

SCALAR_RECORDS = frozenset(
    {
        "FLOW-JA-FACE",
        "FLOW RIGHT FACE",
        "FLOW FRONT FACE",
        "FLOW LOWER FACE",
        "DATA-SPDIS",
        "DATA-SAT",
    }
)
"""Budget records that are not a per-cell term of the water balance."""

COMPONENTS = {
    "RCHA": "recharge",
    "RCH": "recharge",
    "RECHARGE": "recharge",
    "DRN": "drain",
    "DRAINS": "drain",
    "DRAIN": "drain",
    "DRAINS (DRT)": "drain",
    "DRN-TO-MVR": "drain_to_mover",
    "LAK-TO-MVR": "lake_to_mover",
    "SFR-TO-MVR": "stream_to_mover",
    "WEL": "well",
    "WELLS": "well",
    "RIV": "river",
    "RIVER LEAKAGE": "river",
    "STREAM LEAKAGE": "stream",
    "LAKE SEEPAGE": "lake",
    "CHD": "constant_head",
    "CONSTANT HEAD": "constant_head",
    "EVT": "evapotranspiration",
    "EVTA": "evapotranspiration",
    "ET": "evapotranspiration",
    "GHB": "general_head",
    "HEAD DEP BOUNDS": "general_head",
    "STORAGE": "storage",
    "STO-SS": "storage_ss",
    "STO-SY": "storage_sy",
    "LAK": "lake",
    "SFR": "stream",
    "MVR": "mover",
}
"""Budget record text of MODFLOW -> budget term name of FIELDS."""


def component(text: str) -> str:
    """The budget term of a record text, its lower-cased text when unknown."""
    key = " ".join(str(text).upper().split())
    return COMPONENTS.get(key, key.lower())


def heads(hds: Path, nlay: int, n: int) -> tuple[np.ndarray, np.ndarray, list]:
    """Every saved head (time, nlay, n), their times (s from the start) and (kstp, kper)."""
    import flopy

    f = flopy.utils.HeadFile(str(hds))
    times = np.asarray(f.get_times(), dtype=float)
    stamps = f.get_kstpkper()
    data = np.stack(
        [np.asarray(f.get_data(totim=t), dtype=np.float64).reshape(nlay, n) for t in times]
    )
    return data, times, stamps


def per_cell(rec, nlay: int, n: int) -> np.ndarray:
    """A budget record as a (nlay, n) float64 array, list records scattered by node."""
    if isinstance(rec, np.ndarray) and rec.dtype.names:
        out = np.zeros((nlay, n), dtype=np.float64)
        idx = np.asarray(rec["node"], dtype=np.int64) - 1
        np.add.at(out, (idx // n, idx % n), np.asarray(rec["q"], dtype=np.float64))
        return out
    return np.asarray(rec, dtype=np.float64).reshape(nlay, n)


def budget(cbc: Path, stamps: list, nlay: int, n: int) -> tuple[dict[str, np.ndarray], list[str]]:
    """Per-cell budget terms (time, nlay, n) in m3/s, one slice per saved head, and their order.

    The steps of a period up to its stamp are averaged, weighted by their length. A second
    record with the same text in one step is dropped, the first one is kept.
    """
    import flopy

    f = flopy.utils.CellBudgetFile(str(cbc), precision="double")
    kk = [tuple(int(v) for v in k) for k in f.get_kstpkper()]
    times = np.asarray(f.get_times(), dtype=float)
    delt = np.diff(np.concatenate(([0.0], times)))
    names = []
    for raw in f.get_unique_record_names():
        text = raw.decode().strip() if isinstance(raw, bytes) else str(raw).strip()
        if " ".join(text.upper().split()) not in SCALAR_RECORDS:
            names.append(text)
    order = [component(t) for t in names]
    groups = _groups(kk, [tuple(int(v) for v in s) for s in stamps])
    out: dict[str, np.ndarray] = {}
    for text, term in zip(names, order, strict=True):
        stack = np.zeros((len(groups), nlay, n))
        for g, steps in enumerate(groups):
            weights = delt[steps] / delt[steps].sum()
            for w, step in zip(weights, steps, strict=True):
                recs = f.get_data(kstpkper=kk[step], text=text)
                stack[g] += (
                    per_cell(recs[0], nlay, n) if w == 1.0 else w * per_cell(recs[0], nlay, n)
                )
        out[term] = stack
    return out, order


def _groups(steps: list[tuple[int, int]], stamps: list[tuple[int, int]]) -> list[list[int]]:
    """For each stamp, the budget steps since the previous stamp (steps past the last are left)."""
    out, start = [], 0
    for stamp in stamps:
        stop = steps.index(stamp) + 1
        out.append(list(range(start, stop)))
        start = stop
    return out


def budget_rows(terms: dict[str, np.ndarray], order: list[str]):
    """One row per saved period and term: inflow and outflow of the whole domain, m3/s."""
    import pandas as pd

    rows = []
    n_time = next(iter(terms.values())).shape[0] if terms else 0
    for t in range(n_time):
        for term in order:
            a = terms[term][t]
            rows.append(
                (
                    t,
                    "domain",
                    term,
                    float(np.sum(np.maximum(a, 0.0))),
                    abs(float(np.sum(np.minimum(a, 0.0)))),
                )
            )
    frame = pd.DataFrame(rows, columns=["timestep", "zone_id", "component", "flux_in", "flux_out"])
    return frame.assign(unit="m3 s-1")


def listing_balance(lst: Path, stamps: list):
    """The water balance of the listing, one row per saved period, from its RATES table.

    The listing prints five digits, read as float32 by flopy, so the totals carry that
    precision. The percent error is recomputed from IN-OUT and the two totals.
    """
    import flopy
    import pandas as pd

    from hydromodpy.budget import percent_error

    inc, _ = flopy.utils.Mf6ListBudget(str(lst)).get_budget()
    keys = [(int(r["time_step"]), int(r["stress_period"])) for r in inc]
    names = inc.dtype.names
    rows = []
    for t, steps in enumerate(_groups(keys, [(int(s[0]), int(s[1])) for s in stamps])):
        lengths = (
            np.asarray([float(inc[i]["tslen"]) for i in steps])
            if "tslen" in names
            else np.ones(len(steps))
        )
        w = lengths / lengths.sum()

        def mean(key, steps=steps, w=w):
            if key not in names:
                return 0.0
            values = [float(inc[i][key]) for i in steps]
            return values[0] if len(values) == 1 else float(np.dot(w, values))

        total_in, total_out = mean("TOTAL_IN"), mean("TOTAL_OUT")
        rows.append(
            {
                "timestep": t,
                "quantity": "water",
                "total_in": total_in,
                "total_out": total_out,
                "storage_in": mean("STO-SS_IN") + mean("STO-SY_IN"),
                "storage_out": mean("STO-SS_OUT") + mean("STO-SY_OUT"),
                "percent_error": percent_error(total_in, total_out, mean("IN-OUT")),
            }
        )
    return pd.DataFrame(rows).assign(unit="m3 s-1")


def listing_discrepancies(lst: Path) -> list[float]:
    """Every PERCENT DISCREPANCY of the model volume budget, in order.

    A package budget block (SFR, LAK, MVR) divides by its own small flows, so only
    the lines under the VOLUME BUDGET FOR ENTIRE MODEL header are kept, as in the v2.
    """
    out = []
    in_model = None
    for line in Path(lst).read_text(errors="replace").splitlines():
        head = line.strip().upper()
        if "BUDGET FOR ENTIRE MODEL" in head:
            in_model = head.startswith("VOLUME")
            continue
        if in_model is False or "PERCENT DISCREPANCY" not in line:
            continue
        for part in line.split("PERCENT DISCREPANCY")[1:]:
            token = part.split("=", 1)[1].split()[0] if "=" in part else ""
            try:
                out.append(float(token))
            except ValueError:
                continue
    return out
