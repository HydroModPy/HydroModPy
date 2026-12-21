"""The Model built from the sections of the oracle runs, compared to the v2 inputs.npz.

Each case is built with the shared `site_grid` helper (the target pipeline site and mesh;
the v2 mesh from `mesh.npz` where the target mesh step does not reproduce it yet, with
the structured shape of the target mesh kept), the data step run offline on a copy of
the raw v2 data folder (`data_of`, as `tests/scenarios/test_data_step.py`), and the
typed sections of the oracle `config.toml`. Every Model array is compared to the
`inputs.npz` key that checks it: ground, disv botm/idomain, the flow properties, rcha,
chd, drn, wel, hfb, the lake connections, the sfr packagedata, the mvr rows and the
`hmp|descent|*` arrays.

Float rows written by the solver as text are compared after the cast of their package:
the list packages (chd, drn, wel, hfb, lak, sfr, mvr, rcha) keep 16 significant digits,
the grid package (disv botm) keeps 15 decimals. Integer rows, every key of lake_e2e and
the soil_e2e rcha keys (binary) are compared bit for bit; the other float rows per
element and relative only (`rtol=2e-15, atol=0`). Each case also declares the oracle
keys it must compare, so a renamed or missing key fails the test instead of being
skipped.
"""

from __future__ import annotations

import dataclasses
import shutil
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from hydromodpy.model.properties import k33_of

ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases"
)
HELPERS = (
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/work/L03/shared"
)
RAW = Path("/home/bb/.cache/hmp-cible-oracle/runs/projects")

pytestmark = pytest.mark.skipif(
    not (ORACLE / "projects").is_dir() or not Path(HELPERS).is_dir(),
    reason="the oracle snapshots or the shared helpers are missing",
)

# case -> (run, raw data folder, the v2 mesh when the target mesh is not equal to it)
CASES = {
    "example_04": ("nancon_intermittence_mf6", RAW / "example_04/data", False),
    "xt3d_tilted_tensor": ("tilted", RAW / "xt3d_tilted_tensor/basetemp/tilted0/data", False),
    "soil_e2e": (
        "soil_replay",
        RAW / "soil_e2e/basetemp/test_a_soil_run_replays_from_i0/ws/data",
        False,
    ),
    "lake_island": ("a6_lake_and_wall", RAW / "lake_island/data", True),
    "lake_e2e": (
        "lake_e2e_",
        RAW / "lake_e2e/basetemp/test_lake_project_e2e_negative0/no_lake_run/data",
        True,
    ),
    "cheze_valley": ("cheze_valley", RAW / "cheze_valley/data", True),
    "sfr_cheze_e2e": (
        "sfr_cheze_e2e_",
        RAW / "sfr_cheze_e2e/basetemp/test_sfr_fed_reservoir_holds_i0/with_sfr/data",
        True,
    ),
}


def config_of(doc):
    """The ProjectConfig when the file validates, else the typed data/simulation/geographic
    sections beside the raw domain and flow dicts (their lots are still porting them)."""
    from pydantic import ValidationError

    from hydromodpy.config.schema import SimulationOptions, data_class, project_class
    from hydromodpy.terrain.site import GeographicOptions

    if not isinstance(doc, dict):
        return doc
    try:
        return project_class().model_validate(doc)
    except ValidationError:
        return SimpleNamespace(
            data=data_class().model_validate(doc.get("data", {})),
            geographic=GeographicOptions.model_validate(doc["geographic"]),
            simulation=SimulationOptions.model_validate(doc.get("simulation", {})),
            domain=doc.get("domain", {}),
            flow=doc.get("flow", {}),
            site=doc.get("site", {}),
        )


def build_model(name: str, run: str, data: Path, v2_mesh: bool, scratch: Path):
    """The Model of one oracle case, built as the pipeline builds it, offline."""
    sys.path.insert(0, HELPERS)
    from oracle_case import grid_of, snapshot
    from site_grid import site_and_grid

    from hydromodpy.call import Bounds, Call
    from hydromodpy.model import build
    from hydromodpy.model.boundaries import DrainRule
    from hydromodpy.model.column import DomainOptions, modflow_column
    from hydromodpy.model.flow import FlowOptions
    from hydromodpy.pipeline.data import data_of
    from hydromodpy.solvers import SOLVERS, solver_section
    from hydromodpy.time import axis_of

    project = scratch / "project"
    site, grid, config, folder = site_and_grid(f"projects/{name}", run, project)
    doc = tomllib.loads((folder / "config.toml").read_text())
    if v2_mesh:
        grid_v2 = grid_of(snapshot(f"projects/{name}/{run}"))
        grid = dataclasses.replace(
            grid_v2, shape=grid.shape if grid.shape is not None else None, crs=site.crs
        )
    shutil.copytree(data, scratch / "data", dirs_exist_ok=True)
    call = dataclasses.replace(
        Call.local(project, data_root=scratch), bounds=Bounds(hosts=frozenset())
    )
    step = data_of(config_of(config), site, call)
    flow = FlowOptions.model_validate(doc["flow"])
    domain = DomainOptions.model_validate(doc.get("domain", {}))
    from hydromodpy.config.schema import SimulationOptions

    sim = SimulationOptions.model_validate(doc.get("simulation", {}))
    time = axis_of(
        sim.time, steady=flow.flow_regime == "steady", first_period_steady=flow.first_period_steady
    )
    solver_options = solver_section().model_validate(doc.get("solver", {}))
    rule = DrainRule(
        solver_options.drain_bed_thickness_m,
        solver_options.drain_conductance_floor_m2_s,
        solver_options.drain_band_depth_m,
        solver_options.sink_fill,
    )
    solver = doc.get("solver", {}).get("backend") or sim.process[0].solvers[0]
    options = getattr(solver_options, solver, None)
    vka = (
        options.process_specific.vka
        if options is not None and hasattr(options, "process_specific")
        else 1.0
    )
    model = build(
        flow,
        domain,
        time,
        grid,
        site,
        SOLVERS[solver].COLUMN or modflow_column,
        drain_rule=rule,
        vka=vka,
        loaded=step.loaded,
        folder=folder,
        domain_extent=doc.get("geographic", {}).get("domain_extent", "box"),
    )
    return model, snapshot(f"projects/{name}/{run}"), vka


def cast16(values) -> np.ndarray:
    """The 16-significant-digit text the solver writes into a list package file."""
    a = np.asarray(values, dtype=float)
    return np.array([float(f"{x:.16g}") for x in a.ravel()]).reshape(a.shape)


def cast15f(values) -> np.ndarray:
    """The fixed 15-decimal text the solver writes into the grid package file (disv)."""
    a = np.asarray(values, dtype=float)
    return np.array([float(f"{x:.15f}") for x in a.ravel()]).reshape(a.shape)


def same(mine, oracle, bit_equal: bool = False) -> bool:
    """The comparison of one key: bit-equal when asked or for an integer row, else
    relative per element (a row the solver wrote as 16-significant-digit text carries
    its rounding, about one ulp of each value)."""
    m, o = np.asarray(mine), np.asarray(oracle)
    if m.shape != o.shape:
        return False
    if bit_equal or o.dtype.kind in "iub":
        return bool(np.array_equal(m, o))
    if o.dtype.kind == "f":
        return bool(np.allclose(m.astype(float), o.astype(float), rtol=2e-15, atol=0.0))
    return bool(np.array_equal(m, o))


def rows_of(model):
    """The boundary rows of the Model, split by kind."""
    from hydromodpy.model.boundaries import Drain, FixedHead

    heads = [b for b in model.boundaries if isinstance(b, FixedHead)]
    drains = [b for b in model.boundaries if isinstance(b, Drain)]
    return heads, drains


# The oracle keys every case must compare (by suffix), so a missing one fails the test.
COMMON_REQUIRED = [
    "|ground|ground",
    "|disv|botm",
    "|disv|idomain",
    "|flow_properties|hydraulic_conductivity",
    "|flow_properties|hydraulic_conductivity_k33",
    "|flow_properties|specific_yield",
    "|flow_properties|specific_storage",
    "|rcha|recharge|0",
    "hmp|descent|receiver",
    "hmp|descent|surface",
    "hmp|descent|dam_foot",
    "hmp|descent|basin",
    "hmp|descent|basin_outlet",
    "hmp|descent|basin_area_m2",
    "hmp|descent|epsilon",
]
DRN = [
    "|drn|stress_period_data|0|cellid",
    "|drn|stress_period_data|0|elev",
    "|drn|stress_period_data|0|cond",
]
REQUIRED = {
    "example_04": COMMON_REQUIRED + DRN + ["|rcha|recharge|35"],
    "xt3d_tilted_tensor": COMMON_REQUIRED
    + DRN
    + [
        "|chd_0|stress_period_data|0|cellid",
        "|chd_0|stress_period_data|0|head",
        "|flow_properties|hydraulic_conductivity_k22",
        "|flow_properties|conductivity_tensor_angle1",
        "|flow_properties|conductivity_tensor_angle2",
        "|flow_properties|conductivity_tensor_angle3",
    ],
    "soil_e2e": COMMON_REQUIRED + DRN + ["|rcha|recharge|99"],
    "lake_island": COMMON_REQUIRED
    + DRN
    + [
        "|chd_0|stress_period_data|0|cellid",
        "|chd_0|stress_period_data|0|head",
        "|wel_0|stress_period_data|0|q",
        "|wel_0|stress_period_data|1|q",
        "|wel_0|stress_period_data|2|q",
        "|hfb|stress_period_data|0|cellid1",
        "|hfb|stress_period_data|0|cellid2",
        "|hfb|stress_period_data|0|hydchr",
        "|lak|connectiondata|cellid",
        "|lak|connectiondata|bedleak",
        "|lak|connectiondata|belev",
        "|lak|connectiondata|telev",
        "|lak|connectiondata|connlen",
        "|lak|connectiondata|connwidth",
        "|rcha|recharge|2",
    ],
    "lake_e2e": COMMON_REQUIRED + DRN,
    "cheze_valley": COMMON_REQUIRED
    + DRN
    + [
        "|wel_0|stress_period_data|0|q",
        "|wel_0|stress_period_data|1|q",
        "|hfb|stress_period_data|0|cellid1",
        "|hfb|stress_period_data|0|hydchr",
        "|lak|connectiondata|cellid",
        "|lak|connectiondata|belev",
        "|sfr|packagedata|cellid",
        "|sfr|packagedata|rtp",
        "|mvr|perioddata|0|id1",
        "|mvr|perioddata|0|id2",
        "|mvr|perioddata|0|value",
    ],
    "sfr_cheze_e2e": COMMON_REQUIRED
    + DRN
    + [
        "|sfr|packagedata|cellid",
        "|sfr|packagedata|rlen",
        "|lak|connectiondata|cellid",
        "|mvr|perioddata|0|id1",
        "|mvr|perioddata|0|value",
        "|rcha|recharge|11",
    ],
}


def checks(model, arr, case: str, vka: float) -> tuple[dict[str, tuple], set[str]]:
    """The comparisons of one case: label -> (mine, oracle), and the oracle keys used."""
    out: dict[str, tuple] = {}
    used: set[str] = set()

    def pick(suffix):
        """The first oracle key ending with `suffix`, registered as used, else None."""
        hits = [k for k in arr if k.endswith(suffix)]
        if hits:
            used.add(hits[0])
            return hits[0]
        return None

    def add(label, mine, suffix):
        key = pick(suffix)
        if key is not None:
            out[label] = (np.asarray(mine), arr[key])

    add("ground", model.column.ground, "|ground|ground")
    add("botm", cast15f(model.column.botm), "|disv|botm")
    add("idomain", model.column.idomain.astype(np.int32), "|disv|idomain")
    for label, suffix in (
        ("K", "|flow_properties|hydraulic_conductivity"),
        ("K33", "|flow_properties|hydraulic_conductivity_k33"),
        ("Sy", "|flow_properties|specific_yield"),
        ("Ss", "|flow_properties|specific_storage"),
        ("K22", "|flow_properties|hydraulic_conductivity_k22"),
    ):
        values = getattr(model, label)
        if label == "K33":
            values = k33_of(model.K, model.K33, vka)  # the solver derives an undeclared K33
        add(label, values, suffix)
    for pid in ("angle1", "angle2", "angle3"):
        key = pick(f"|flow_properties|conductivity_tensor_{pid}")
        if key is not None:
            mine = model.angles.get(pid) if model.angles else None
            out[pid] = (
                np.asarray(mine if mine is not None else np.zeros_like(arr[key])),
                arr[key],
            )
    for key in sorted(k for k in arr if "|rcha|recharge|" in k and "_ssic" not in k):
        period = int(key.rsplit("|", 1)[1])
        # the soil replay writes binary rcha, every other run writes the text row
        mine = model.recharge[period] if case == "soil_e2e" else cast16(model.recharge[period])
        add(f"rcha {period}", mine, key)
    heads, drains = rows_of(model)
    if (key := pick("|chd_0|stress_period_data|0|cellid")) is not None:
        cells = np.array(
            [[lay, c] for b in heads for lay, c in zip(b.layers, b.cells, strict=True)], dtype=float
        )
        out["chd cells"] = (cells, arr[key])
        head_key = pick("|chd_0|stress_period_data|0|head")
        heads_row = np.array([h for b in heads for h in b.head[0]], dtype=float)
        out["chd head"] = (cast16(heads_row), arr[head_key])
    if drains and (key := pick("|drn|stress_period_data|0|cellid")) is not None:
        d = drains[0]
        cells = np.array([[lay, c] for lay, c in zip(d.layers, d.cells, strict=True)], dtype=float)
        out["drn cells"] = (cells, arr[key])
        out["drn elev"] = (cast16(d.elevation), arr[pick("|drn|stress_period_data|0|elev")])
        cond = d.conductance if d.conductance.ndim == 1 else d.conductance[0]
        out["drn cond"] = (cast16(cond), arr[pick("|drn|stress_period_data|0|cond")])
    for key in sorted(k for k in arr if "|wel_" in k and k.endswith("|q")):
        period = int(key.split("|")[-2])
        used.add(key)
        out[f"wel q{period}"] = (cast16(np.array([w.rate[period] for w in model.wells])), arr[key])
    if (key := pick("|hfb|stress_period_data|0|cellid1")) is not None:
        rows = [
            (lay, a, b, h)
            for bar in model.barriers
            for lay, a, b, h in zip(bar.layer, bar.cell_a, bar.cell_b, bar.hydchr, strict=True)
        ]
        out["hfb cellid1"] = (np.array([[r[0], r[1]] for r in rows], dtype=float), arr[key])
        out["hfb cellid2"] = (
            np.array([[r[0], r[2]] for r in rows], dtype=float),
            arr[pick("|hfb|stress_period_data|0|cellid2")],
        )
        out["hfb hydchr"] = (
            cast16(np.array([r[3] for r in rows])),
            arr[pick("|hfb|stress_period_data|0|hydchr")],
        )
    if model.lakes and (key := pick("|lak|connectiondata|cellid")) is not None:
        lake = model.lakes[0]
        pairs = np.array(
            [[int(lay), int(c)] for lay, c in zip(lake.conn_layer, lake.conn_cell, strict=True)],
            dtype=float,
        )
        for label, suffix, mine in (
            ("lak cellid", "|lak|connectiondata|cellid", pairs),
            ("lak bedleak", "|lak|connectiondata|bedleak", cast16(lake.conn_bedleak)),
            ("lak belev", "|lak|connectiondata|belev", cast16(lake.conn_belev)),
            ("lak telev", "|lak|connectiondata|telev", cast16(lake.conn_telev)),
            ("lak connlen", "|lak|connectiondata|connlen", cast16(lake.conn_len)),
            ("lak connwidth", "|lak|connectiondata|connwidth", cast16(lake.conn_width)),
        ):
            add(label, mine, suffix)
    if model.rivers and (key := pick("|sfr|packagedata|cellid")) is not None:
        net = model.rivers[0]
        out["sfr cellid"] = (
            np.array(
                [[int(lay), int(c)] for lay, c in zip(net.layer, net.cell, strict=True)],
                dtype=float,
            ),
            arr[key],
        )
        for field in ("rlen", "rwid", "rgrd", "rtp", "rbth", "rhk", "man", "ustrf"):
            add(f"sfr {field}", cast16(getattr(net, field)), f"|sfr|packagedata|{field}")
    if (key := pick("|mvr|perioddata|0|id1")) is not None:
        rows = [(t.from_id, t.to_id, t.value) for t in model.transfers]
        out["mvr id1"] = (np.array([r[0] for r in rows], dtype=np.int64), arr[key])
        out["mvr id2"] = (
            np.array([r[1] for r in rows], dtype=np.int64),
            arr[pick("|mvr|perioddata|0|id2")],
        )
        out["mvr value"] = (
            cast16(np.array([r[2] for r in rows])),
            arr[pick("|mvr|perioddata|0|value")],
        )
    d = model.descent
    for field in (
        "receiver",
        "surface",
        "base_level",
        "constant_head",
        "raised",
        "channel",
        "pinned",
        "dam_foot",
        "n_raised",
        "max_raise_m",
        "n_lake_flooded",
        "max_lake_flood_m",
        "n_pinned_raised",
        "max_pinned_raise_m",
        "basin",
    ):
        key = f"hmp|descent|{field}"
        used.add(key)
        out[f"descent {field}"] = (np.asarray(getattr(d, field)), arr[key])
    for label, field in (
        ("descent outlet", "basin_outlet"),
        ("descent area", "basin_area_m2"),
        ("descent epsilon", "epsilon"),
    ):
        key = f"hmp|descent|{field}"
        used.add(key)
        out[label] = (np.asarray(getattr(d, field)), arr[key])
    if "hmp|descent|catchment_fraction" in arr:
        used.add("hmp|descent|catchment_fraction")
        out["descent fraction"] = (
            np.asarray(d.catchment_fraction),
            arr["hmp|descent|catchment_fraction"],
        )
    return out, used


@pytest.mark.parametrize("case", sorted(CASES))
def test_the_model_matches_the_oracle(case, scratch):
    run, data, v2_mesh = CASES[case]
    model, snap, vka = build_model(case, run, data, v2_mesh, scratch)
    z = np.load(snap / "inputs.npz")
    arr = {k: z[k] for k in z.files}
    out, used = checks(model, arr, case, vka)
    assert out, "no oracle key to compare"
    missing = [s for s in REQUIRED[case] if not any(k.endswith(s) for k in used)]
    assert not missing, f"{case}: oracle keys not compared: {missing}"
    bad = {
        label: (m, o)
        for label, (m, o) in out.items()
        if not same(
            m, o, bit_equal=case == "lake_e2e" or (case == "soil_e2e" and label.startswith("rcha "))
        )
    }
    assert not bad, f"{case}: " + "; ".join(
        f"{label}: shapes {np.shape(m)} vs {np.shape(o)}, max gap "
        f"{float(np.max(np.abs(np.asarray(m, dtype=float) - np.asarray(o, dtype=float)))) if np.shape(m) == np.shape(o) and np.asarray(o).dtype.kind == 'f' else 'shape'}"
        for label, (m, o) in bad.items()
    )


# --- the loaded per-lake chronicles bound to the lake forcings --------------------------


def _row_grid():
    """One row of three 10 m x 10 m cells: cell 1 is the lake."""
    from hydromodpy.grid import Grid

    vertices = np.array(
        [
            (0.0, 10.0),
            (10.0, 10.0),
            (20.0, 10.0),
            (30.0, 10.0),
            (0.0, 0.0),
            (10.0, 0.0),
            (20.0, 0.0),
            (30.0, 0.0),
        ]
    )
    cells = np.array([[0, 1, 5, 4], [1, 2, 6, 5], [2, 3, 7, 6]], dtype=np.int64)
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=vertices[cells].mean(axis=1),
        engine="regular",
        shape=(1, 3),
        crs="EPSG:2154",
    )


def _row_column(grid):
    from hydromodpy.model.column import Column

    n = grid.n_cells
    return Column(
        ground=np.full(n, 10.0),
        top=np.full(n, 10.0),
        botm=np.stack([np.full(n, 5.0), np.full(n, 0.0)]),
        idomain=np.ones((2, n), dtype=np.int32),
    )


def _three_period_time(steady=(True, False, False)):
    from hydromodpy.time import TimeAxis

    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    return TimeAxis(
        start=t0,
        ends=np.array(
            [
                t0 + np.timedelta64(31, "D"),
                t0 + np.timedelta64(59, "D"),
                t0 + np.timedelta64(90, "D"),
            ],
            dtype="datetime64[s]",
        ),
        steady=np.asarray(steady, dtype=bool),
        nstp=np.ones(3, dtype=np.int64),
        tsmult=np.ones(3),
    )


def _lake_inflow_loaded(station_id: str, value: float = 2.0) -> object:
    from hydromodpy.data.source import Loaded, Record

    t0 = np.datetime64("2003-01-01T00:00:00", "s")
    stamps = t0 + np.arange(90).astype("timedelta64[D]")
    return Loaded(
        "lake_inflow",
        records=(
            Record(
                stamps=stamps.astype("datetime64[s]"),
                values=np.full(90, value),
                unit="m3/s",
                source="file",
                station_id=station_id,
            ),
        ),
    )


def test_a_loaded_lake_inflow_reaches_the_lake_forcing():
    """A loaded per-lake chronicle is bound to the lake inflow, per period, in SI."""
    from hydromodpy.model.lakes import LakeOptions, lake_records
    from hydromodpy.model.model import lake_series_of

    grid = _row_grid()
    column = _row_column(grid)
    time = _three_period_time()
    lake = LakeOptions.model_validate({"enabled": True, "bedleak": 1e-6, "initial_stage": 9.0})
    loaded = {"lake_inflow": _lake_inflow_loaded("r")}
    series = lake_series_of(loaded, time, {"r": lake})
    assert series == {"r": {"inflow": [2.0, 2.0, 2.0]}}
    abacus = {"r": {"stage": [8.0, 10.0], "volume": [0.0, 200.0], "sarea": [50.0, 100.0]}}
    records = lake_records(
        {"r": lake},
        grid,
        column,
        {"r": [1]},
        abacus,
        time=time,
        folder=Path("."),
        series_values=series,
    )
    # the managed inflow is zeroed on the steady first period
    np.testing.assert_array_equal(records[0].forcings["inflow"], [0.0, 2.0, 2.0])


def test_a_chronicle_for_an_unknown_lake_is_refused():
    """A loaded chronicle no enabled lake can take is refused, never dropped."""
    from hydromodpy.errors import ConfigError
    from hydromodpy.model.lakes import LakeOptions
    from hydromodpy.model.model import lake_series_of

    lake = LakeOptions.model_validate({"enabled": True, "bedleak": 1e-6, "initial_stage": 9.0})
    loaded = {"lake_withdrawal": _lake_inflow_loaded("nope")}
    with pytest.raises(ConfigError, match="cannot be bound") as excinfo:
        lake_series_of(loaded, _three_period_time(), {"r": lake})
    assert excinfo.value.code == "E101"
