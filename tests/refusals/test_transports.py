"""Refusals of the transports, one input per row: the error class and its code.

The configuration rows are refused by `load` alone, before any solver runs: a project that
asks for a transport its flow cannot feed is refused offline. The build rows solve (or
build) one small flow first, then refuse what `solve` refuses when it plays the transport
behind it.
"""

from __future__ import annotations

import dataclasses
import types
from pathlib import Path

import numpy as np
import pytest
from pydantic import BaseModel, ConfigDict

from hydromodpy.call import Call
from hydromodpy.config.load import load
from hydromodpy.errors import ConfigError, SolverError
from hydromodpy.pipeline.run import run_file
from hydromodpy.solvers import SOLVERS, TRANSPORTS, mf6, mf6_gwt, nwt, solve
from tests.unit.test_mf6_build import fixed_head, small_model

ISLAND = """export = []

[workflow]
mode = "simulation"

[site]
name = "island"

[geographic]
source_mode = "synthetic"

[geographic.synthetic]
case_id = "island"

[geographic.synthetic.grid]
length_x = 610.0
length_y = 610.0
nx = 31
ny = 31

[geographic.synthetic.topography]
kind = "radial_island"
base_elevation = -1.0
island_radius = 200.0
crest_elevation = 12.0

[domain.depth_model]
kind = "flat_substratum"
substratum_elevation = -5.0

[domain.layers]
nlay = 1

[data]
types = ["oceanic"]

[data.oceanic]
sources = [{ source = "constant", value = 0.0 }]

[flow]
flow_regime = "transient"
first_period_steady = false
param_list = ["K", "Sy", "Ss"]

[flow.param.K.field]
id = "K"
kind = "homogeneous"
unit = "m/s"
value = 5e-06

[flow.param.Sy.field]
id = "Sy"
kind = "homogeneous"
unit = "-"
value = 0.1

[flow.param.Ss.field]
id = "Ss"
kind = "homogeneous"
unit = "m-1"
value = 1e-05

[flow.bc.ocean]
enabled = true
id = "ocean"
value = 0.0
description = "ocean"
units = "m"
kind = "dirichlet"
data_value = false
application_domain = "top"

[flow.ic]

[flow.sinks_sources.recharge]
enabled = true
values = [1.0, 4.0, 2.0]

[transport]
{transport_section}

[simulation]
name = "{name}"

[simulation.time]
start_datetime = 2003-01-01 00:00:00
end_datetime = 2003-03-31 00:00:00
step_value = 1
step_unit = "month"
coverage_policy = "ignore"

{processes}
[simulation.results]
keep_solver_files = true

[solver]

[display]
enabled = false

[observation]
"""

FLOW_PROCESS = '[[simulation.process]]\nid = "flow_main"\nkind = "flow"\nsolvers = ["modflow6"]\n\n'
TRANSPORT_PROCESS = (
    '[[simulation.process]]\nid = "tr"\nkind = "transport"\nsolvers = ["{name}"]\n\n'
)
SOLUTE_SECTION = "[transport.modflow6]\nsconc_input = 0.05\nporosity = 0.2\n"


def write_project(scratch: Path, name: str, processes: str, transport_section: str) -> Path:
    """Write one small island project with the given processes and [transport] section."""
    text = ISLAND
    for key, value in (
        ("transport_section", transport_section),
        ("name", name),
        ("processes", processes),
    ):
        text = text.replace("{" + key + "}", value)
    project = scratch / f"{name}.toml"
    project.write_text(text, encoding="utf-8")
    return project


# --- the configuration, refused by `load` before any solver runs ---------------------------


@pytest.mark.parametrize(
    ("processes", "transport_section", "words"),
    [
        (
            TRANSPORT_PROCESS.format(name="modflow6") + FLOW_PROCESS,
            SOLUTE_SECTION,
            "transport, flow",
        ),
        (
            FLOW_PROCESS + FLOW_PROCESS.replace('"flow_main"', '"flow_2"'),
            SOLUTE_SECTION,
            "flow, flow",
        ),
        (
            FLOW_PROCESS + TRANSPORT_PROCESS.format(name="nope"),
            SOLUTE_SECTION,
            "no transport named 'nope'",
        ),
        (
            FLOW_PROCESS + TRANSPORT_PROCESS.format(name="modflow6"),
            SOLUTE_SECTION + "no_such_key_xyz = 1\n",
            "no_such_key_xyz",
        ),
        (FLOW_PROCESS, SOLUTE_SECTION, "[transport.modflow6] is written and no process plays it"),
        (
            FLOW_PROCESS + TRANSPORT_PROCESS.format(name="modflow6"),
            SOLUTE_SECTION + "[transport.modflow6_prt]\nporosity = 0.2\n",
            "[transport.modflow6_prt] is written and no process plays it",
        ),
        (
            FLOW_PROCESS + TRANSPORT_PROCESS.format(name="modflow6"),
            SOLUTE_SECTION + 'spc_name = ".."\n',
            "spc_name",
        ),
    ],
)
def test_a_broken_transport_setup_is_refused_at_load(processes, transport_section, words, scratch):
    project = write_project(scratch, "refused", processes, transport_section)
    with pytest.raises(ConfigError) as caught:
        load(project)
    assert caught.value.code == "E101"
    assert words in str(caught.value)


@pytest.mark.parametrize(
    ("transport", "section", "words"),
    [
        ("modflow6", "sconc_input = [0.05, 0.05]", "sconc_input has 2 values for 3 periods"),
        ("modflow6_prt", "release_times = [1000.0]", "release before the end"),
        ("modflow6_prt", 'release_zone = "custom"\nparticle_cell_ids = [99999]', "99999"),
    ],
)
def test_a_transport_no_flow_can_save_is_refused_before_the_run(transport, section, words, scratch):
    """The model and the options say it all, so no flow is solved and no run folder is made."""
    project = write_project(
        scratch,
        "early",
        FLOW_PROCESS + TRANSPORT_PROCESS.format(name=transport),
        f"[transport.{transport}]\nporosity = 0.2\n{section}\n",
    )
    with pytest.raises(SolverError) as caught:
        run_file(project)
    assert caught.value.code == "E405"
    assert words in str(caught.value)
    assert not (scratch / "runs").exists() or not any((scratch / "runs").iterdir())


@pytest.mark.parametrize("name", sorted(set(TRANSPORTS) - set(SOLVERS)))
def test_a_transport_named_without_its_flow_says_what_is_missing(name, scratch):
    model = small_model(nrow=1, ncol=5, boundaries=(fixed_head([0], 9.0),))
    with pytest.raises(SolverError, match="upstream=\\(sim,\\)") as caught:
        solve(model, name, TRANSPORTS[name].Options(), Call.local(scratch))
    assert caught.value.code == "E407"


# --- the transport behind its flow, refused by `solve` --------------------------------------


def built_flow(scratch: Path, name: str = "modflow6"):
    """A small strip and its built (not run) flow, the one a transport follows."""
    model = small_model(nrow=1, ncol=5, boundaries=(fixed_head([0], 9.0),))
    options = (
        mf6.Options(name="m", runtime={"mf6_outer_dvclose": 1e-9, "mf6_inner_dvclose": 1e-10})
        if name == "modflow6"
        else nwt.Options(name="f")
    )
    flow = solve(model, name, options, Call.local(scratch / f"flow_{name}"), build_only=True)
    return model, flow, Call.local(scratch)


def plugin_transport(requires) -> types.ModuleType:
    """A transport module written in the test, with the REQUIRES it is given."""
    plugin = types.ModuleType("plugin_transport")

    class Options(BaseModel):
        model_config = ConfigDict(extra="forbid")

    plugin.KIND = "transport"
    plugin.REQUIRES = requires
    plugin.SUPPORTS = frozenset()
    plugin.MESHES = frozenset({"regular"})
    plugin.COLUMN = None
    plugin.MUTABLE = frozenset()
    plugin.WRITES = ("idomain",)
    plugin.Options = Options
    plugin.build = lambda *a, **k: None
    plugin.run = lambda sim, on_step=None: sim
    plugin.read = lambda sim, store, keep=None: None
    return plugin


@pytest.mark.parametrize(
    ("row", "code", "words"),
    [
        ("no_flow", "E407", "got 0"),
        ("wrong_flow", "E407", "not of modflow_nwt"),
        ("lacks_face_flow", "E407", "face_flow"),
        ("two_flows", "E407", "got 2"),
        ("sconc_input_length", "E405", "sconc_input has 3 values for 1 periods"),
        ("no_porosity_sy_zero", "E405", "needs the porosity"),
        ("flow_files_gone", "E406", "which are gone"),
    ],
)
def test_a_transport_behind_a_flow_it_cannot_read_is_refused(row, code, words, scratch):
    model, flow, call = built_flow(scratch, "modflow6")
    nwt_model, nwt_flow, nwt_call = built_flow(scratch / "nwt", "modflow_nwt")
    options = mf6_gwt.Options(porosity=0.2, sconc_input=0.05)
    if row == "no_flow":
        with pytest.raises(SolverError) as caught:
            solve(model, mf6_gwt, options, call)
    elif row == "wrong_flow":
        with pytest.raises(SolverError) as caught:
            solve(model, mf6_gwt, options, nwt_call, upstream=(nwt_flow,), build_only=True)
    elif row == "lacks_face_flow":
        plugin = plugin_transport((("field", "face_flow"),))
        with pytest.raises(SolverError) as caught:
            solve(model, plugin, plugin.Options(), nwt_call, upstream=(nwt_flow,), build_only=True)
    elif row == "two_flows":
        with pytest.raises(SolverError) as caught:
            solve(model, mf6_gwt, options, call, upstream=(flow, flow), build_only=True)
    elif row == "sconc_input_length":
        with pytest.raises(SolverError) as caught:
            solve(
                model,
                mf6_gwt,
                mf6_gwt.Options(porosity=0.2, sconc_input=[0.1, 0.2, 0.3]),
                call,
                upstream=(flow,),
                build_only=True,
            )
    elif row == "no_porosity_sy_zero":
        dry = dataclasses.replace(model, Sy=np.zeros_like(model.Sy))
        with pytest.raises(SolverError) as caught:
            solve(dry, mf6_gwt, mf6_gwt.Options(), call, upstream=(flow,), build_only=True)
    else:  # flow_files_gone: the folder of the flow holds no file anymore
        empty = scratch / "empty"
        empty.mkdir()
        gone = dataclasses.replace(flow, folder=empty)
        with pytest.raises(SolverError) as caught:
            solve(model, mf6_gwt, options, call, upstream=(gone,), build_only=True)
    assert caught.value.code == code
    assert words in str(caught.value)
