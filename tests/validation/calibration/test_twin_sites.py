"""Site twins: one twin for each way sites share a parameter.

Four planes of 1000 x 1000 m, each with its own slope, one head observed at the cell
(0, 5, 8) of its truth run. The law of K over the sites is known: one value per site
(`independent`), one value for all of them (`across = "shared"`), one value per class of
the `geology` column (`classes`), and a straight line in the `relief` column
(`along`, so log10 K = a + b relief). Each mode goes through `campaign.calibrate` on a
`[sites]` table, and the values found on each site must match the law within 5 %.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from hydromodpy.config.load import load
from tests.small_project import TEXT, small

MODES = ("independent", "shared", "classes", "along")
"""The four ways sites share a parameter."""

RELIEF_M = {"a": 10.0, "b": 15.0, "c": 20.0, "d": 30.0}
"""The right-to-left amplitude of each plane, m, also its `relief` column."""

GEOLOGY = {"a": "granite", "b": "granite", "c": "schist", "d": "schist"}
"""The class of each site, the `geology` column."""

LAW = {
    "independent": {"a": 1e-5, "b": 3e-5, "c": 8e-6, "d": 2e-5},
    "shared": {site: 2e-5 for site in RELIEF_M},
    "classes": {"a": 3e-5, "b": 3e-5, "c": 2e-5, "d": 2e-5},
    "along": {site: 10.0 ** (-5.0 + 0.02 * relief) for site, relief in RELIEF_M.items()},
}
"""The K each site was run with, m/s, by mode.

Two values are searched at once in `classes`, so each needs a head that moves with its K. Under
8e-6 m/s the drains hold the head of c and d at the ground, and the search ends anywhere there."""

SHARING = {
    "independent": "",
    "shared": 'across = "shared"',
    "classes": 'classes = "geology"',
    "along": 'along = "relief"',
}
"""The word of [calibration.parameters.K] of each mode."""

RECOVERY_REL = 0.05
"""The band the law must be found back in, relative."""

STEADY = TEXT.replace('step = "1 month"\nfirst_period = "steady"', 'regime = "steady"').replace(
    "values = [1.0, 0.4, 0.9, 1.6, 0.2, 0.0, 0.1, 0.0, 0.5, 1.2, 1.4, 0.7]", "value = 0.8"
)
"""The steady plane of one site, as a TOML text."""

HEAD_CELL = (0, 5, 8)
"""The cell whose head each site observes, (layer, row, column)."""

HEAD_FLAT = HEAD_CELL[1] * 10 + HEAD_CELL[2]
"""The same cell flattened row-major: the head field is (time, layer, cell)."""


def _build(root: Path, mode: str) -> None:
    """Write the project, run the truth of each site, and write the [sites] table."""
    from hydromodpy.pipeline.run import run

    (root / "project.toml").write_text(STEADY)
    law = LAW[mode]
    rows = [
        "site,relief,geology,site.synthetic.right_to_left_amplitude,"
        "calibration.targets.head.observed,calibration.weight"
    ]
    for site, relief in RELIEF_M.items():
        truth = run(
            small(
                root,
                f'run.name="t{site}"',
                f"model.K={law[site]}",
                f"site.synthetic.right_to_left_amplitude={relief}",
                'model.drain.bed_thickness="1 m"',
            )
        )
        head = float(truth.field("head").values[-1, 0, HEAD_FLAT])
        weight = 2 if site == "d" else 1
        rows.append(f"{site},{relief},{GEOLOGY[site]},{relief},[{head!r}],{weight}")
    (root / "sites.csv").write_text("\n".join(rows) + "\n")
    (root / "project.toml").write_text(
        STEADY
        + f"""
[sites]
table = "sites.csv"
[calibration]
name = "reg"
parallel = 4
method = {{ name = "scipy_nelder_mead", xatol = 0.005 }}
[calibration.parameters.K]
bounds = ["1e-6 m/s", "1e-4 m/s"]
scale = "log"
{SHARING[mode]}
[calibration.targets.head]
observed = [0.0]
variable = "head"
cell = [0, 5, 8]
metric = "rmse"
accuracy = "0.01 m"
"""
    )


@pytest.mark.validation
@pytest.mark.slow
@pytest.mark.parametrize("mode", MODES)
def test_a_sites_twin_finds_the_law_of_its_mode(mode: str, scratch) -> None:
    """The values found on each site match the law of the mode within 5 %."""
    from hydromodpy.campaign.calibrate import calibrate

    _build(scratch, mode)
    session = calibrate(load(scratch / "project.toml"))
    law = LAW[mode]
    errors = {}
    for site, values in session.site_values.items():
        errors[site] = abs(values["K"] / law[site] - 1.0)
    print(
        f"{mode}: "
        + ", ".join(f"{site} {err:.3%}" for site, err in errors.items())
        + f", {len(session.trials())} trials, status {session.status}"
    )
    assert session.status == "completed"
    assert max(errors.values()) <= RECOVERY_REL, f"{mode}: errors {errors}"
