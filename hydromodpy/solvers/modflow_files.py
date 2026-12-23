"""The files MODFLOW 6 and MODFLOW-NWT write in the same form: heads, listing, budget names.

Both programs save the heads in one binary form, print the closure of their budget with the same
words in the listing, and name a flow after its package. Heads are in m, times in s.
"""

from __future__ import annotations

import re
from pathlib import Path

import numpy as np

COMPONENTS = {
    "RCH": "budget_recharge",
    "RCHA": "budget_recharge",
    "RECHARGE": "budget_recharge",
    "DRN": "budget_drain",
    "DRAIN": "budget_drain",
    "DRAINS": "budget_drain",
    "DRAINS (DRT)": "budget_drain",
    "DRN-TO-MVR": "budget_drain_to_mover",
    "LAK-TO-MVR": "transfer_lake",
    "SFR-TO-MVR": "transfer_stream",
    "MVR": "transfer_mover",
    "WEL": "budget_well",
    "WELLS": "budget_well",
    "RIV": "budget_river",
    "RIVER LEAKAGE": "budget_river",
    "STREAM LEAKAGE": "budget_stream",
    "SFR": "budget_stream",
    "LAK": "budget_lake",
    "LAKE SEEPAGE": "budget_lake",
    "CHD": "budget_constant_head",
    "CONSTANT HEAD": "budget_constant_head",
    "EVT": "budget_evapotranspiration",
    "EVTA": "budget_evapotranspiration",
    "ET": "budget_evapotranspiration",
    "GHB": "budget_general_head",
    "HEAD DEP BOUNDS": "budget_general_head",
    "STORAGE": "budget_storage",
    "STO-SS": "budget_storage_elastic",
    "STO-SY": "budget_storage_yield",
}
"""Budget record of MODFLOW 6 or MODFLOW-NWT -> its name in `FIELDS`."""


def component(text: str) -> str:
    """The `FIELDS` name of a MODFLOW budget record or package type.

    Parameters
    ----------
    text : str
        Name of a budget record or package type, in any case. Set in
        `solvers.modflow6.run_modflow._step` or `solvers.modflow_nwt.flow.budget`.

    Returns
    -------
    str
        Name in `FIELDS`, the text in lower case when `COMPONENTS` does not hold it.
    """
    label = " ".join(str(text).upper().split())
    return COMPONENTS.get(label, label.lower())


def saved_heads(
    hds: Path, nlay: int, n: int
) -> tuple[np.ndarray, np.ndarray, list[tuple[int, int]]]:
    """The saved heads (T, nlay, n) in m, their times in s and their (kstp, kper) from 0.

    Parameters
    ----------
    hds : Path
        Binary head file of MODFLOW.
    nlay : int
        Number of layers.
    n : int
        Number of cells in a layer.

    Returns
    -------
    heads : np.ndarray
        Saved heads, (T, nlay, n), in m.
    times : np.ndarray
        Their times, (T,), in s.
    stamps : list[tuple[int, int]]
        Their (kstp, kper), from 0.
    """
    import flopy

    file = flopy.utils.HeadFile(str(hds))
    try:
        times = np.asarray(file.get_times(), dtype=float)
        stamps = [(int(kstp), int(kper)) for kstp, kper in file.get_kstpkper()]
        data = np.stack([file.get_data(totim=t).reshape(nlay, n) for t in times]).astype(float)
    finally:
        file.close()
    return data, times, stamps


def listing_discrepancies(listing: Path) -> list[float]:
    """The percent discrepancy of the volume budget of the whole model, at each print.

    Parameters
    ----------
    listing : Path
        Listing file of a MODFLOW run. Set in `solvers.modflow6.results.write` or
        `solvers.modflow_nwt.flow.read`.

    Returns
    -------
    list[float]
        Percent discrepancy of the volume budget of the whole model, in print order.
    """
    found: list[float] = []
    whole_model = True
    for line in Path(listing).read_text(encoding="utf-8", errors="replace").splitlines():
        title = line.strip().upper()
        if "BUDGET FOR ENTIRE MODEL" in title:
            whole_model = title.startswith("VOLUME")  # a package prints its own budget
        elif whole_model:
            values = re.findall(r"PERCENT DISCREPANCY\s*=\s*(\S+)", line)
            found += [float(value) for value in values]
    return found
