"""Two lakes, a stream and the mover, ex-gwf-lak-p02 (Merritt and Konikow, 2000).

The `Model` of `lak_cases.p02_model` (2 lakes, 22 reaches, 4 transfers) runs in SI on DISV
with a stage-volume table derived from the geometry. The final stages are compared with the
published ones within 0.05 ft. Each lake has 45 connections: `lake_connections` skips a
lake neighbour on every layer, so the inset layer-1 lake has no bank connection toward it.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.solvers.modflow6 import results as mf6_read
from hydromodpy.store import MemoryStore

from .lak_cases import (
    CFD_TO_M3_PER_S,
    FEET_TO_M,
    P02_TOLERANCES,
    PUBLISHED_MVR_SPD,
    p02_model,
    p02_runtime,
    solve_case,
)

# The published block names the mover packages SFR-1 and LAK-1, the solver SFR and LAK.
_PNAME_MAP = {"SFR-1": "SFR", "LAK-1": "LAK"}


@pytest.mark.transient
@pytest.mark.mf6
@pytest.mark.binary
@pytest.mark.slow
@pytest.mark.allow_subprocess
def test_sfr_lak_mvr_p02_matches_published_stages(scratch: Path) -> None:
    tolerances = P02_TOLERANCES
    published = tolerances["published"]

    model = p02_model()
    sim = solve_case(model, "lakp02", scratch, **p02_runtime())
    store = MemoryStore()
    mf6.read(sim, store)
    assert "head" in store.fields

    # The MVR period rows are the published ones.
    mvr = sim.native["gwf"].get_package("MVR")
    spd = mvr.perioddata.get_data()[0]
    mvr_rows = [
        [
            str(row["pname1"]),
            int(row["id1"]),
            str(row["pname2"]),
            int(row["id2"]),
            str(row["mvrtype"]).upper(),
            float(row["value"]),
        ]
        for row in spd
    ]
    published_mapped = [
        [_PNAME_MAP[r[0]], r[1], _PNAME_MAP[r[2]], *r[3:]] for r in PUBLISHED_MVR_SPD
    ]
    assert mvr_rows == published_mapped
    assert int(mvr.maxpackages.get_data()) == 2

    # The published final lake stages.
    header, rows = mf6_read.read_obs(sim.folder / f"{sim.native['sim_name']}.lak.obs.bin")
    col = {name: i for i, name in enumerate(header)}
    last = rows[-1]
    lake1_stage_ft = float(last[col["LAKE1_STAGE"]]) / FEET_TO_M
    lake2_stage_ft = float(last[col["LAKE2_STAGE"]]) / FEET_TO_M
    stage_tol = float(tolerances["stage"]["final_stage_abs_error_ft"])
    assert lake1_stage_ft == pytest.approx(float(published["lake1_final_stage_ft"]), abs=stage_tol)
    assert lake2_stage_ft == pytest.approx(float(published["lake2_final_stage_ft"]), abs=stage_tol)

    # All four movers carry water at the end.
    header, rows = mf6_read.read_obs(sim.folder / f"{sim.native['sim_name']}.sfr.obs.bin")
    col = {name: i for i, name in enumerate(header)}
    last = rows[-1]
    transfers_cfd = {
        "sfr7_to_lak1": abs(float(last[col["R7_TO_MVR"]])) / CFD_TO_M3_PER_S,
        "lak1_to_sfr8": abs(float(last[col["R8_FROM_MVR"]])) / CFD_TO_M3_PER_S,
        "sfr13_to_lak2": abs(float(last[col["R13_TO_MVR"]])) / CFD_TO_M3_PER_S,
        "lak2_to_sfr14": abs(float(last[col["R14_FROM_MVR"]])) / CFD_TO_M3_PER_S,
    }
    min_transfer = float(tolerances["mvr"]["min_transfer_cfd"])
    for name, value in transfers_cfd.items():
        assert value > min_transfer, f"mover '{name}' carried no water ({value} cfd)"

    discrepancies = mf6_read.listing_discrepancies(sim.folder / f"{sim.native['sim_name']}.lst")
    assert discrepancies, "no budget percent discrepancy in the listing"
    budget_percent_discrepancy = float(discrepancies[-1])
    assert abs(budget_percent_discrepancy) <= float(
        tolerances["budget"]["budget_percent_discrepancy"]
    )

    # Connections per lake, see the module docstring.
    lak = sim.native["gwf"].get_package("LAK")
    lake_of = np.array([int(row["ifno"]) for row in lak.connectiondata.get_data()])
    assert list(np.bincount(lake_of)) == [45, 45]
