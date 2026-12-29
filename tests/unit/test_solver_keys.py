"""The keys of the solver tables: each way to write one, and the input file it reaches."""

from __future__ import annotations

import dataclasses
import re

import jsonschema
import numpy as np
import pytest
from pydantic import ValidationError

from hydromodpy.call import Call
from hydromodpy.config.explain import explain
from hydromodpy.config.load import load, read_assignments
from hydromodpy.config.schema import json_schema
from hydromodpy.config.write import project_text as written_out
from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.model.wells import Well
from hydromodpy.solvers import read, solve
from hydromodpy.solvers.boussinesq import flow as bq
from hydromodpy.solvers.modflow6 import flow as mf6
from hydromodpy.solvers.modflow6 import particles as prt
from hydromodpy.solvers.modflow6 import solute as gwt
from hydromodpy.solvers.modflow_nwt import flow as nwt
from hydromodpy.solvers.modflow_nwt import particles as modpath
from hydromodpy.solvers.modflow_nwt import solute as mt3dms
from hydromodpy.store import MemoryStore
from tests.scenarios.test_modpath_runs import strip
from tests.scenarios.test_transport_chains import CHAINS, project_text
from tests.small_lakes_and_streams import sfr_model, spilling_lake_model
from tests.unit.test_boussinesq import small_model as small_boussinesq
from tests.unit.test_mf6_build import drain, fixed_head, small_model, time_axis
from tests.unit.test_mt3dms import needs_binaries, strip_model

# --- the ways to write a key of a sub-table ---


def island(scratch, flow="modflow6", section="", name="project.toml"):
    path = scratch / name
    path.write_text(project_text("keys", flow, section), encoding="utf-8")
    return path


def test_a_sub_table_is_read_from_the_file_an_overlay_and_a_set(scratch):
    section = "ats = true\n[solver.start]\nclosure = 0.01\n\n[solver.time_steps]\ncut = 4\n"
    study = island(scratch, section=section + CHAINS["gwt"]["section"])
    overlay = scratch / "finer.toml"
    overlay.write_text("[transport.NO3.closure]\nzero_order_step = 0.3\n", encoding="utf-8")
    project = load(
        study,
        (overlay,),
        read_assignments(["solver.time_steps.growth=2", "solver.start.closure=1 mm"]),
    )
    assert project.solver.start.closure == pytest.approx(1e-3)
    assert (project.solver.time_steps.cut, project.solver.time_steps.growth) == (4.0, 2.0)
    assert project.transport["NO3"].closure.zero_order_step == 0.3
    assert project.transport["NO3"].closure.concentration == 1e-8  # the others keep their default

    said = explain("solver.time_steps.growth", project)
    assert said["value"] == 2
    assert said["description"]
    again = scratch / "again.toml"
    again.write_text(written_out(project), encoding="utf-8")
    assert load(again).solver == project.solver


def test_the_linear_solve_of_mt3dms_is_read_from_an_overlay_and_explained(scratch):
    study = island(scratch, "modflow_nwt", CHAINS["mt3dms"]["section"])
    overlay = scratch / "finer.toml"
    overlay.write_text("[transport.NO3.linear_solve]\nclosure = 1e-6\n", encoding="utf-8")
    project = load(study, (overlay,), read_assignments(["transport.NO3.time_steps.courant=0.5"]))
    assert project.transport["NO3"].linear_solve.closure == 1e-6
    assert project.transport["NO3"].time_steps.courant == 0.5
    assert explain("transport.any.linear_solve.preconditioner")["default"] == "cholesky"


@pytest.mark.parametrize(
    ("flow", "section", "words"),
    [
        ("modflow6", "[solver.time_steps]\ncut = 1.0", "solver.time_steps.cut"),
        ("modflow6", "[solver.newton_solve]\nleast_damping = 0.1", "newton_solve"),
        ("boussinesq", "[solver.newton_solve]\nrelease_ladder = [4, 2]", "release_ladder with 1"),
        ("modflow_nwt", CHAINS["mt3dms"]["section"] + "time_steps = { courant = 2 }", "courant"),
    ],
)
def test_a_value_no_solver_can_take_is_refused_at_load(flow, section, words, scratch):
    with pytest.raises(ConfigError, match=words):
        load(island(scratch, flow, section))


def test_the_json_schema_knows_the_sub_tables():
    check = jsonschema.Draft202012Validator(json_schema())
    good = {
        "name": "modflow6",
        "ats": True,
        "time_steps": {"growth": 2},
        "start": {"closure": "1 mm"},
    }
    bad = good | {"time_steps": {"grow": 2}}
    wrong = {
        name: [e for e in check.iter_errors({"solver": solver}) if "solver" in e.json_path]
        for name, solver in (("good", good), ("bad", bad))
    }
    assert not wrong["good"]
    assert wrong["bad"]


# --- the input file each key reaches ---


def built(model, scratch, **options):
    return mf6.build(model, mf6.Options(**options), Call.local(scratch)).folder


def words_of(folder, suffix: str) -> str:
    """The text of the input files of one package, in small letters with single spaces."""
    texts = [path.read_text() for path in sorted(folder.rglob(f"*{suffix}"))]
    assert texts, f"no {suffix} in {folder}"
    return " ".join(" ".join(texts).lower().split())


def plain_numbers(text: str) -> str:
    """The text with each number in its shortest form, 0.0001 for 1.00000E-04."""
    number = r"(?<![\w.])[-+]?\d+\.?\d*(?:e[-+]?\d+)?(?![\w.])"
    return re.sub(number, lambda m: m[0] if m[0].isdigit() else repr(float(m[0])), text)


def flopy_of(folder):
    """The MODFLOW-NWT model of a folder, read back by flopy."""
    import flopy

    (name,) = folder.glob("*.nam")
    return flopy.modflow.Modflow.load(
        name.name, model_ws=str(folder), version="mfnwt", check=False, verbose=False
    )


def test_the_adaptive_step_and_the_wells_of_modflow6_take_their_numbers(scratch):
    model = small_model(time=time_axis((1.0,), nstp=4), wells=(Well("w", 0, 4, np.array([-1e-4])),))
    folder = built(
        model, scratch, ats=True, time_steps={"cut": 3.0, "growth": 1.5}, well_reduction=0.4
    )
    row = words_of(folder, ".ats").split("begin perioddata")[1].split()[:6]
    assert [float(w) for w in row[4:]] == [1.5, 3.0]  # period, dt0, dtmin, dtmax, growth, cut
    reduced = words_of(folder, ".wel").split("auto_flow_reduce")[1].split()[0]
    assert float(reduced) == pytest.approx(0.4)


def test_the_lakes_of_modflow6_take_their_surface_depression(scratch):
    model = spilling_lake_model()
    folder = built(model, scratch, surface_water={"surface_depression": "0.25 m"})
    assert float(words_of(folder, ".lak").split("surfdep")[1].split()[0]) == 0.25


def test_the_transport_of_modflow6_takes_its_closure():
    options = gwt.Options(porosity=0.2, closure={"concentration": 1e-6}, recharge_concentration=2.0)
    assert gwt.concentration_closure(options, np.array([2.0])) == pytest.approx(2e-6)


@needs_binaries
def test_nwt_takes_its_closure_in_m3_per_second(scratch):
    folder = solve(
        strip(3600.0),
        "modflow_nwt",
        nwt.Options(fluxtol=1.25e-4),
        Call.local(scratch),
    ).folder
    assert " 1.250e-04 " in words_of(folder, ".nwt")


@pytest.mark.parametrize(
    ("options", "flags"),
    [
        ({}, (1, 1, 2)),
        ({"weak_sinks": "stop", "weak_sources": "stop", "extend_tracking": False}, (2, 2, 1)),
    ],
)
def test_modpath_takes_its_way_through_a_weak_sink(options, flags, scratch):
    model = strip(3600.0)
    flow = solve(model, "modflow_nwt", nwt.Options(), Call.local(scratch))
    options = modpath.Options(porosity=0.2, **options)
    folder = solve(model, "modpath", options, Call.local(scratch), upstream=(flow,)).folder
    (file,) = folder.rglob("*.mpsim")
    row = next(
        words
        for line in file.read_text().splitlines()
        if len(words := line.split()) == 12 and all(w.isdigit() for w in words)
    )
    assert (int(row[2]), int(row[3]), int(row[5])) == flags


def test_the_seepage_bed_and_the_newton_numbers_reach_the_boussinesq_solver():
    model = small_boussinesq()
    mesh = bq.mesh_of(model)
    conductance, _ = bq.drain_by_period(model, mesh, 1, 2.0)
    np.testing.assert_allclose(conductance[0], mesh.K * mesh.area / 2.0)
    numbers = bq.Options(newton_solve={"dense_iterations": 7, "sparse_iterations": 8})
    assert [bq.runtime_of(numbers, e).max_iterations for e in ("local", "scipy_sparse")] == [7, 8]


@needs_binaries
def test_mt3dms_takes_its_steps_and_its_closure(scratch):
    model = strip_model(time=time_axis((1.0,)))
    flow = solve(
        model, "modflow_nwt", mt3dms.flow_options(nwt.Options()), Call.local(scratch / "flow")
    )
    options = mt3dms.Options(
        porosity=0.2,
        dry_share=0.02,
        keep_dry_mass=False,
        time_steps={"courant": 0.5, "most": 777},
        linear_solve={
            "closure": 1e-4,
            "outer_iterations": 7,
            "inner_iterations": 33,
            "preconditioner": "ssor",
        },
    )
    folder = solve(model, "mt3dms", options, Call.local(scratch / "mt"), upstream=(flow,)).folder
    mxiter, iter1, isolve, _, _, cclose, _ = words_of(folder, ".gcg").split()
    assert (mxiter, iter1, isolve, float(cclose)) == ("7", "33", "2", 1e-4)
    assert float(words_of(folder, ".adv").split()[1]) == 0.5
    btn = words_of(folder, ".btn")
    assert " 777 " in btn
    assert "drycell" not in btn


# --- the options of the programs, played by the programs themselves ---


def seeping_model():
    """The strip of `small_model` with a drain, a well and a transient day."""
    rows = drain([1, 2], [8.0, 8.5])
    west = fixed_head([0], 9.0)
    wells = (Well("w", 0, 4, np.array([-1e-6])),)
    return small_model(time=time_axis((1.0,), nstp=4), boundaries=(west, rows), wells=wells)


MATRIX = {
    "relaxation_gamma": 0.3,
    "relaxation_theta": 0.75,
    "relaxation_kappa": 0.05,
    "relaxation_momentum": 0.002,
    "backtracking_tolerance": 1.2,
    "backtracking_reduction": 0.35,
    "backtracking_residual": 0.004,
    "relaxation_factor": 0.5,
    "orthogonalizations": 3,
    "scaling_method": "diagonal",
    "closure_rule": "relative_rclose",
    "no_pseudo_transient": "all",
}
RIVER = {
    "river_iterations": 55,
    "river_depth_change": 1e-4,
    "river_sweeps": 7,
}
STEPS = {"first": "1 h", "longest": "5 h", "outer_fraction": 0.4, "river_courant": 0.9}


@pytest.mark.parametrize(
    ("model", "options", "suffix", "words"),
    [
        (
            seeping_model,
            {"matrix_solver": MATRIX, "backtracking_number": 4, "inner_rclose": 1e-7},
            ".ims",
            [
                "under_relaxation_gamma 0.3",
                "under_relaxation_theta 0.75",
                "under_relaxation_kappa 0.05",
                "under_relaxation_momentum 0.002",
                "backtracking_tolerance 1.2",
                "backtracking_reduction_factor 0.35",
                "backtracking_residual_limit 0.004",
                "relaxation_factor 0.5",
                "number_orthogonalizations 3",
                "scaling_method diagonal",
                "relative_rclose",
                "no_ptc all",
            ],
        ),
        (
            seeping_model,
            {"ats": True, "time_steps": {"outer_fraction": 0.4}},
            ".ims",
            ["ats_outer_maximum_fraction 0.4"],
        ),
        (seeping_model, {"ats": True, "time_steps": STEPS}, ".ats", [" 3600.0 60.0 18000.0 "]),
        (
            seeping_model,
            {"flow_terms": {"cell_averaging": "logarithmic", "highest_saturation": True}},
            ".npf",
            ["alternative_cell_averaging logarithmic", "highest_cell_saturation"],
        ),
        (
            seeping_model,
            {
                "newton": False,
                "flow_terms": {"vertical_conductance": "dewatered", "perched": True},
            },
            ".npf",
            ["variablecv dewatered", "perched"],
        ),
        (
            seeping_model,
            {"xt3d": True, "full_gradient": {"right_hand_side": True}},
            ".npf",
            ["xt3d rhs"],
        ),
        (
            seeping_model,
            {"flow_terms": {"confined_storage": True}},
            ".sto",
            ["ss_confined_only"],
        ),
        (
            seeping_model,
            {"newton": False, "flow_terms": {"fixed_cell": True}},
            ".rcha",
            ["fixed_cell"],
        ),
        (
            seeping_model,
            {"flow_terms": {"drain_depth": "10 cm"}},
            ".drn",
            ["auxiliary drain_depth", "auxdepthname drain_depth", " 0.1 "],
        ),
        (
            seeping_model,
            {"well_reduction_length": "50 cm"},
            ".wel",
            ["auto_flow_reduce 0.5", "flow_reduction_length"],
        ),
        (
            lambda: sfr_model(None),
            {"surface_water": RIVER},
            ".sfr",
            ["maximum_iterations 55", "maximum_depth_change 0.0001", "picard_iterations 7"],
        ),
        (
            spilling_lake_model,
            {"surface_water": {"lake_iterations": 66, "lake_stage_change": 1e-4}},
            ".lak",
            ["maximum_iterations 66", "maximum_stage_change 0.0001"],
        ),
    ],
)
def test_modflow6_runs_with_each_of_its_options(model, options, suffix, words, scratch):
    done = solve(model(), "modflow6", mf6.Options(**options), Call.local(scratch))
    text = plain_numbers(words_of(done.folder, suffix))
    assert [word for word in words if word not in text] == []


def test_a_river_that_stores_water_limits_the_adaptive_step(scratch):
    model = sfr_model(None)
    (river,) = model.rivers
    model = dataclasses.replace(model, rivers=(dataclasses.replace(river, storage=True),))
    folder = built(model, scratch, ats=True, time_steps={"river_courant": 0.9})
    assert "ats_courant 0.9" in plain_numbers(words_of(folder, ".sfr"))


@pytest.mark.parametrize(
    ("options", "words"),
    [
        ({"time_steps": {"growth": 2.0}}, "ats = true"),
        ({"newton": False, "well_reduction_length": 0.5}, "newton = true"),
        ({"well_reduction": 0.2, "well_reduction_length": 0.5}, "keep one"),
        ({"under_relaxation": "none", "matrix_solver": {"relaxation_gamma": 0.1}}, "gamma"),
        ({"under_relaxation": "simple", "matrix_solver": {"relaxation_theta": 0.5}}, "dbd"),
        ({"complexity": "moderate", "matrix_solver": {"backtracking_reduction": 0.5}}, "number"),
        ({"matrix_solver": {"backtracking_reduction": 0.5}}, "number"),
        ({"matrix_solver": {"closure_rule": "strict"}}, "inner_rclose"),
        (
            {
                "newton": False,
                "linear_acceleration": "cg",
                "matrix_solver": {"orthogonalizations": 2},
            },
            "bicgstab",
        ),
        ({"flow_terms": {"perched": True}}, "newton = false"),
        ({"newton": False, "flow_terms": {"highest_saturation": True}}, "newton = true"),
        ({"newton": False, "matrix_solver": {"no_pseudo_transient": "all"}}, "newton = true"),
        ({"xt3d": True, "flow_terms": {"cell_averaging": "amt-lmk"}}, "xt3d = false"),
        ({"xt3d": False, "full_gradient": {"right_hand_side": True}}, "needs xt3d"),
    ],
)
def test_modflow6_refuses_a_key_that_nothing_reads(options, words):
    with pytest.raises(ValidationError, match=words):
        mf6.Options(**options)


def test_a_mesh_that_needs_the_full_gradient_refuses_the_mean_of_k(scratch):
    model = small_model(angles={"angle2": np.full((1, 5), 5.0)})
    with pytest.raises(SolverError, match="E405.*cell_averaging"):
        built(model, scratch, flow_terms={"cell_averaging": "logarithmic"})


RELAXATION = {"theta": 0.6, "kappa": 2e-5, "gamma": 0.01, "momentum": 0.2}
BACK = {"iterations": 12, "tolerance": 1.3, "reduction": 0.8}


@needs_binaries
@pytest.mark.parametrize(
    ("options", "numbers"),
    [
        (
            {
                "linmeth": 1,
                "backflag": 1,
                "backtracking": BACK,
                "gmres": {"iterations": 60, "factorization": 1, "fill_level": 6, "restart": 11},
                "stoptol": 1e-9,
            },
            [0.6, 2e-5, 0.01, 0.2, 1, 12, 1.3, 0.8, 60, 1, 6, 1e-9, 11],
        ),
        (
            {
                "xmd": {
                    "acceleration": "orthomin",
                    "ordering": "md",
                    "fill_level": 4,
                    "orthogonalizations": 8,
                    "reduced_system": True,
                    "residual_reduction": 1e-8,
                    "drop_terms": False,
                    "drop_tolerance": 1e-3,
                    "closure": 1e-5,
                    "iterations": 70,
                }
            },
            [0.6, 2e-5, 0.01, 0.2, 0, 1, 2, 4, 8, 1, 1e-8, 0, 1e-3, 1e-5, 70],
        ),
    ],
    ids=["gmres", "xmd"],
)
def test_nwt_runs_with_the_numbers_that_are_specified(options, numbers, scratch):
    asked = nwt.Options(complexity="specified", relaxation=RELAXATION, **options)
    folder = solve(strip(3600.0), "modflow_nwt", asked, Call.local(scratch)).folder
    written = words_of(folder, ".nwt").split("specified")[1].split()
    assert [float(word) for word in written] == numbers


@needs_binaries
def test_nwt_runs_with_the_options_of_its_other_packages(scratch):
    plain = strip(3600.0)
    model = dataclasses.replace(
        plain,
        wells=(Well("w", 0, 5, np.array([-1e-6])),),
        recharge=np.full((plain.time.ends.size, plain.grid.n_cells), 1e-9),
    )
    asked = nwt.Options(
        recharge_layer="first",
        cell_averaging="logarithmic",
        fixed_head_flow=True,
        well_reduction=0.2,
    )
    folder = solve(model, "modflow_nwt", asked, Call.local(scratch)).folder
    assert "chtoch" in words_of(folder, ".bas")
    assert "specify 0.2 0" in words_of(folder, ".wel")
    assert flopy_of(folder).upw.layavg.array.tolist() == [1]
    assert flopy_of(folder).rch.nrchop == 1


@pytest.mark.parametrize(
    ("options", "words"),
    [
        ({"backflag": 1}, "specified"),
        ({"stoptol": 1e-9}, "specified"),
        ({"relaxation": RELAXATION}, "specified"),
        ({"complexity": "specified", "stoptol": 1e-9}, "linmeth = 1"),
        ({"complexity": "specified", "linmeth": 1, "xmd": {"iterations": 9}}, "linmeth = 2"),
        ({"complexity": "specified", "backtracking": BACK}, "backflag = 1"),
        ({"ievt": 2}, "nevtop = 2"),
        ({"iphdry": 0, "hdry": -50.0}, "iphdry = 1"),
    ],
)
def test_nwt_refuses_a_key_that_nothing_reads(options, words):
    with pytest.raises(ValidationError, match=words):
        nwt.Options(**options)


def test_the_retry_of_boussinesq_needs_its_limit():
    with pytest.raises(ValidationError, match="vi_max_substeps"):
        bq.Options(vi_retry=True)
    with pytest.raises(ValidationError, match="vi_retry"):
        bq.Options(vi_max_substeps=8)


@needs_binaries
def test_mt3dms_runs_with_the_options_of_its_packages(scratch):
    model = strip_model(time=time_axis((1.0,)))
    flow = solve(
        model, "modflow_nwt", mt3dms.flow_options(nwt.Options()), Call.local(scratch / "flow")
    )
    options = mt3dms.Options(
        porosity=0.2,
        disp_long=5.0,
        scheme="upstream",
        cross_dispersion=False,
        time_steps={"first": "10 min", "growth": 1.5, "longest": "2 h"},
        linear_solve={"preconditioner": "ssor", "relaxation": 1.2, "full_dispersion": True},
    )
    done = solve(model, "mt3dms", options, Call.local(scratch / "mt"), upstream=(flow,))
    btn = plain_numbers(words_of(done.folder, ".btn"))
    assert " 600 50000 1.5 7200" in btn
    assert "nocross" in words_of(done.folder, ".dsp")
    gcg = words_of(done.folder, ".gcg").split()
    assert (gcg[2], gcg[3], float(gcg[4])) == ("2", "1", 1.2)


@pytest.mark.parametrize("key", ["growth", "longest"])
def test_the_explicit_scheme_refuses_the_steps_it_does_not_read(key):
    steps = {"growth": 2.0} if key == "growth" else {"longest": "1 h"}
    with pytest.raises(ValidationError, match="upstream"):
        mt3dms.Options(time_steps=steps)
    with pytest.raises(ValidationError, match="ssor"):
        mt3dms.Options(linear_solve={"relaxation": 1.5})


def test_the_transports_of_modflow6_run_with_their_options(scratch):
    model = seeping_model()
    # the drain depth is a column of its own beside the face PRT reads
    asked = mf6.Options(ats=True, flow_terms={"drain_depth": 0.1})
    flow = solve(model, "modflow6", asked, Call.local(scratch / "flow"))
    options = gwt.Options(porosity=0.2, disp_long=2.0, step_crossing=0.8, scheme="UTVD")
    done = solve(model, "modflow6_gwt", options, Call.local(scratch / "gwt"), upstream=(flow,))
    assert "scheme utvd" in words_of(done.folder, ".adv")
    assert "ats_percel 0.8" in plain_numbers(words_of(done.folder, ".adv"))
    options = prt.Options(
        porosity=0.2,
        weak_sinks="stop",
        drape=True,
        release_tolerance=1e-7,
        check_coordinates=False,
    )
    done = solve(model, "modflow6_prt", options, Call.local(scratch / "prt"), upstream=(flow,))
    text = plain_numbers(words_of(done.folder, ".prp"))
    asked = ("stop_at_weak_sink", "drape", "release_time_tolerance 1e-07", "check_method none")
    assert [word for word in asked if word not in text] == []
    assert "auxiliary drain_depth iflowface" in words_of(done.folder, ".drn")


def test_the_dispersion_and_the_step_of_gwt_are_checked(scratch):
    model = seeping_model()
    flow = solve(model, "modflow6", mf6.Options(), Call.local(scratch / "flow"))
    plain = gwt.Options(porosity=0.2, disp_long=2.0, dispersion_gradient=False)
    done = solve(
        model,
        "modflow6_gwt",
        plain,
        Call.local(scratch / "gwt"),
        upstream=(flow,),
        build_only=True,
    )
    assert "scheme upstream" in words_of(done.folder, ".adv")
    assert "xt3d_off" in words_of(done.folder, ".dsp")
    with pytest.raises(SolverError, match="ats = true"):
        solve(
            model,
            "modflow6_gwt",
            gwt.Options(porosity=0.2, step_crossing=0.8),
            Call.local(scratch / "no"),
            upstream=(flow,),
        )


def test_modpath_slows_the_particles_and_stops_them(scratch):
    model = strip(5.0e7)  # long enough for every particle to leave
    flow = solve(model, "modflow_nwt", nwt.Options(), Call.local(scratch))
    ends = {}
    for name, more in {
        "plain": {},
        "slowed": {"retardation": 2.0},
        "stopped": {"stop_travel_time": "10 days"},
    }.items():
        options = modpath.Options(porosity=0.2, **more)
        done = solve(model, "modpath", options, Call.local(scratch / name), upstream=(flow,))
        store = MemoryStore(precision="exact")
        read(done, store)
        ends[name] = float(np.max(store.tables["particle_tracks"]["time"]))
    assert ends["slowed"] == pytest.approx(2.0 * ends["plain"], rel=1e-3)
    assert ends["stopped"] == pytest.approx(10 * 86400.0, rel=1e-6)
    late = modpath.Options(porosity=0.2, stop_travel_time="6e7 s")
    with pytest.raises(SolverError, match="E405.*stop_travel_time"):
        modpath.foresee(model, late)
