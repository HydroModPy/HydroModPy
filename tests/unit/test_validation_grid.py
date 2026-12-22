"""What the validation grid must refuse: a case that looks right because nobody looked."""

from __future__ import annotations

import json
import math
from dataclasses import replace

import numpy as np
import pytest

from tests.regression import signature
from validation_cases import run_cases
from validation_cases.cases import CASES
from validation_cases.cases.confined_wells_2d import build_hantush
from validation_cases.grid import binaries_of, convergence_order, faults, solved, variants


def _solved(case_id: str, folder, build=None):
    case = CASES[case_id]
    case = case if build is None else replace(case, build=build)
    variant = next(v for v in variants(case) if v.label == "modflow6_voronoi")
    if variant.missing:
        pytest.skip(variant.missing)
    return case, solved(case, variant, case.h, folder)


@pytest.mark.parametrize(
    ("errors", "limits", "halved", "said"),
    [
        ({"rms": 0.1}, {"rms": 0.2}, {"rms": 0.05}, []),
        ({"rms": 0.3}, {"rms": 0.2}, {"rms": 0.15}, ["rms is 0.3, over its limit 0.2"]),
        ({"rms": math.nan}, {"rms": 0.2}, None, ["rms is nan, over its limit 0.2"]),
        ({"rms": 0.1}, {"rms": 0.2}, {"rms": math.nan}, ["rms is nan at half the cell size"]),
        ({"rms": 0.1}, {}, None, ["rms has no limit"]),
        ({}, {"rms": 0.2}, None, ["the limit rms has no error"]),
        (
            {"rms": 0.1},
            {"rms": 0.2},
            {"rms": 0.09},
            ["the order of convergence is 0.15, under 0.8"],
        ),
    ],
)
def test_what_fails_a_case(errors, limits, halved, said):
    order = None
    if halved and "rms" in errors:
        order = convergence_order(errors["rms"], halved["rms"])
    assert faults(errors, limits, order, 0.8, halved) == said


def test_a_case_that_raised_takes_the_place_of_its_older_row(scratch, monkeypatch):
    held = json.loads(run_cases.RESULTS.read_text(encoding="utf-8"))["rows"]
    gone = {**held[0], "label": "a_solver_the_case_no_longer_names"}
    monkeypatch.setattr(run_cases, "RESULTS", scratch / "results.json")
    run_cases.RESULTS.write_text(json.dumps({"rows": [*held, gone]}), encoding="utf-8")
    broken = {"case": held[1]["case"], "label": held[1]["label"], "faults": ["HMPY.E500: no"]}
    skipped = {"case": held[2]["case"], "label": held[2]["label"], "skipped": "no program"}
    run_cases.write([broken, skipped])
    assert json.loads(run_cases.RESULTS.read_text(encoding="utf-8"))["rows"] == [
        broken if row is held[1] else row for row in held
    ]


def test_an_unknown_label_is_refused(capsys):
    with pytest.raises(SystemExit):
        run_cases.main(["--label", "modflow_6"])
    assert "invalid choice: 'modflow_6'" in capsys.readouterr().err


def test_a_transport_case_names_the_program_of_its_transport():
    assert binaries_of("modflow_nwt", CASES["ogata_banks_1d"]) == ("mfnwt", "mt3dusgs")
    assert binaries_of("modflow_nwt", CASES["dupuit_fixed_head_1d"]) == ("mfnwt",)


def test_particles_that_stop_on_the_way_are_lost(scratch):
    case, played = _solved("uniform_velocity_particles_1d", scratch)
    assert case.compare(played).errors["free_cells_without_particle"] == 0
    tracks = played.tables["particle_tracks"].sort_values(["particle", "step"])
    cut = replace(
        played, tables={**played.tables, "particle_tracks": tracks.groupby("particle").head(3)}
    )
    assert case.compare(cut).errors["free_cells_without_particle"] > 0


def test_a_well_three_metres_off_and_a_wrong_storage_are_seen(scratch):
    """The probes stand while the leakage settles: later ones would not see the storage."""

    def moved(h, mesh):
        model = build_hantush(h, mesh)
        beside = int(np.argmin(np.hypot(*(model.grid.centres - (3.0, 0.0)).T)))
        return replace(model, wells=(replace(model.wells[0], cell=beside),))

    def stored(h, mesh):
        model = build_hantush(h, mesh)
        return replace(model, Ss=1.5 * model.Ss)

    limits = CASES["hantush_jacob_leaky_aquifer_2d"].limits["modflow6_voronoi"]
    for name, build in (("moved", moved), ("stored", stored)):
        case, played = _solved("hantush_jacob_leaky_aquifer_2d", scratch / name, build)
        assert case.compare(played).errors["max_rel_error"] > limits["max_rel_error"], name


def test_a_number_the_regression_does_not_know_is_a_failure():
    frozen = signature.load()
    name = next(iter(frozen["projects"]))
    found = {key: entry["value"] for key, entry in frozen["projects"][name]["numbers"].items()}
    assert signature.check(name, found, frozen) == []
    [said] = signature.check(name, found | {"budget_new": -1.0}, frozen)
    assert "budget_new: the run gives -1 and signatures.json has no such number" in said
