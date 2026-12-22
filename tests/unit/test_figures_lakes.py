"""The abacus and the water budget of a lake, on a hand-made run.

The run of `tests.unit.run_folders` is completed here with what two lakes need: `open_water` on
cells 0 to 3, a ground of 55, 56, 57 and 58 m on these cells (60 m elsewhere), one abacus file per
lake in the inputs of the provenance (a CSV for LAKE1, a parquet for LAKE2, both without a
`lake_id` column, so the `lake_id` of their source in the config gives the lake), a weir crest of
25 m for LAKE1 in the configuration, and the series of the stations `lake:LAKE1` and
`lake:LAKE2` in the table `timeseries`.

The flows of the lakes are fixed numbers written with the signs the solver writes them: positive
when water enters the lake, except `outlet_outflow` which is positive when the water leaves,
and `lake_bed_vertical_exchange`, a part of `aquifer_to_lake` that must not be stacked again. The
budget closes: the sum of the flows with these signs is -0.0015 m3/s and `lake_storage` is
+0.0015 m3/s, so the residual against the storage change is zero.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from hydromodpy.errors import DisplayError
from hydromodpy.figures import lakes
from hydromodpy.runs import identity
from hydromodpy.runs.run import Run
from hydromodpy.runs.zarr_store import FolderStore
from tests.unit.run_folders import CONFIG, N_CELLS, N_LAYERS, make_run, time_of


@pytest.fixture(scope="module")
def scratch_dir() -> Path:
    """A folder on disk under HMP_TEST_SCRATCH_ROOT, shared by the tests of this file."""
    root = Path(os.environ.get("HMP_TEST_SCRATCH_ROOT", Path.home() / ".cache/hmp-test-scratch"))
    made = root / (uuid.uuid4().hex[:12] + "-lake")
    made.mkdir(parents=True)
    return made


LAKE, OTHER = "LAKE1", "LAKE2"
STAGES = [56.0, 57.0, 58.0]
VOLUMES = [100.0, 300.0, 900.0]
AREAS = [100.0, 200.0, 300.0]
OTHER_STAGES = [60.0, 61.0]
OTHER_VOLUMES = [5000.0, 9000.0]
OTHER_AREAS = [500.0, 600.0]
# the flows of the lakes at each of the 12 periods, m3/s, with the signs the solver writes them:
# positive enters the lake, except outlet_outflow which leaves it
FLOWS = {
    "rainfall": 0.001,
    "runoff": 0.0002,
    "inflow": 0.0003,
    "outlet_inflow": 0.0001,
    "from_mover": 0.0005,
    "aquifer_to_lake": -0.001,
    "lake_bed_vertical_exchange": 0.0004,  # a part of aquifer_to_lake, not stacked again
    "evaporation": -0.0005,
    "withdrawal": -0.0001,
    "outlet_outflow": 0.002,
}
STACKED = [name for name in FLOWS if name != "lake_bed_vertical_exchange"]
CLOSURE = sum(FLOWS[name] for name in STACKED if name != "outlet_outflow") - FLOWS["outlet_outflow"]
STORAGE = -CLOSURE  # lake_storage, so the residual of the closure against -storage is zero


def _lake_run(root: Path, name: str, stage_of) -> Run:
    """A sealed run of `tests.unit.run_folders` with two lakes, their abacus files and series."""
    run = make_run(root / name)
    ends, _, _ = time_of()
    n = len(ends)
    store = FolderStore(
        run.path, run.run_id, n_cells=N_CELLS, n_layers=N_LAYERS, precision="exact", n_time=n
    )
    # the lakes cover cells 0 to 3, with a ground that rises by one metre per cell
    open_water = np.zeros(N_CELLS, dtype=bool)
    open_water[:4] = True
    store.write_array(
        "open_water",
        open_water,
        ("face",),
        {"long_name": "Cells whose surface-water extent is an input of the model", "units": "1"},
    )
    ground = np.full(N_CELLS, 60.0)
    ground[:4] = 55.0 + np.arange(4)
    store.write_field("ground_altitude", ground)
    # one abacus file per lake, without a lake_id column: the source gives the lake
    first = root / "lac0.csv"
    first.write_text(
        "stage,volume,sarea\n"
        + "".join(f"{s},{v},{a}\n" for s, v, a in zip(STAGES, VOLUMES, AREAS))
    )
    second = root / "lac1.parquet"
    pd.DataFrame({"stage": OTHER_STAGES, "volume": OTHER_VOLUMES, "sarea": OTHER_AREAS}).to_parquet(
        second
    )
    provenance = identity.provenance_of(run.path)
    provenance = {k: v for k, v in provenance.items() if k not in ("schema", "version")}
    provenance["inputs"] = [
        {"source": "lake_abacus_file", "path": str(first)},
        {"source": "lake_abacus_file", "path": str(second)},
    ]
    identity.write_provenance(run.path, provenance)
    # the abacus sources of the project and the weir crest of the first lake
    (run.path / "config.toml").write_text(
        CONFIG
        + f'\n[data.lake_abacus]\n[[data.lake_abacus.sources]]\nsource = "file"\npath = "{first}"\nlake_id = "{LAKE}"\n'
        f'[[data.lake_abacus.sources]]\nsource = "file"\npath = "{second}"\nlake_id = "{OTHER}"\n'
        f'\n[model.lakes.{LAKE}]\nbed_leakance = 1e-6\n\n[[model.lakes.{LAKE}.outlets]]\ntype = "weir"\ncrest = "25 m"\n'
    )
    # the series of the two lakes at their stations
    times = pd.to_datetime(ends.astype("datetime64[s]").astype("int64"), unit="s", utc=True)
    rows = []
    for lake, stages in ((LAKE, stage_of(n)), (OTHER, stage_of(n) + 40.0)):
        station = f"lake:{lake}"
        for variable, values in (
            ("stage", stages),
            ("lake_volume", 1000.0 + 10.0 * np.arange(n)),
            ("lake_storage", np.full(n, STORAGE)),
            *[(name, np.full(n, value)) for name, value in FLOWS.items()],
        ):
            rows.append(
                pd.DataFrame(
                    {
                        "station_id": station,
                        "variable": variable,
                        "source": "model",
                        "component": "",
                        "timestep": np.arange(n),
                        "time": times,
                        "value": values,
                        "unit": "m"
                        if variable == "stage"
                        else ("m3" if variable == "lake_volume" else "m3 s-1"),
                    }
                )
            )
    (run.path / "tables" / "timeseries.parquet").unlink()
    store.write_table("timeseries", pd.concat(rows))
    return run


@pytest.fixture(scope="module")
def run(scratch_dir: Path) -> Run:
    """The two-lake run, the stage of LAKE1 rising by one metre per period."""
    return _lake_run(scratch_dir, "lake", lambda n: 20.0 + np.arange(n))


@pytest.fixture(scope="module")
def flat(scratch_dir: Path) -> Run:
    """The same run with a stage that never moves, so the run reached one level only."""
    return _lake_run(scratch_dir, "flat", lambda n: np.full(n, 25.0))


def test_the_lake_abacus_table_gives_the_project_abacus(run: Run):
    table = lakes.lake_abacus_table(run, lake=LAKE)
    assert list(table.columns) == ["stage", "volume", "sarea"]
    assert list(table["stage"]) == STAGES
    assert list(table["volume"]) == VOLUMES  # the abacus of the project
    assert list(table["sarea"]) == AREAS
    assert table.attrs["lake"] == LAKE
    assert table.attrs["stage_range"] == (20.0, 31.0)  # the stage of the run, 20 + t
    assert table.attrs["weir"] == 25.0


def test_each_lake_reads_its_own_abacus_file_csv_or_parquet(run: Run):
    other = lakes.lake_abacus_table(run, lake=OTHER)
    assert list(other["stage"]) == OTHER_STAGES
    assert list(other["volume"]) == OTHER_VOLUMES  # the parquet file, not the first one
    assert list(other["sarea"]) == OTHER_AREAS
    assert other.attrs["lake"] == OTHER


def test_the_lake_abacus_draws_the_abacus_the_shading_and_the_weir(run: Run):
    fig = lakes.lake_abacus(run, lake=LAKE)
    assert len(fig.axes) == 2  # the stage axis and the area axis on top
    ax, top = fig.axes
    assert len(ax.lines) == 2  # the volume curve and the weir crest
    assert np.allclose(ax.lines[0].get_xdata(), np.asarray(VOLUMES) / 1.0e6)
    assert np.allclose(ax.lines[0].get_ydata(), STAGES)
    assert len(top.lines) == 1  # the area curve on the top axis
    assert np.allclose(top.lines[0].get_xdata(), np.asarray(AREAS) / 1.0e6)
    weir = [line for line in ax.lines if np.allclose(np.asarray(line.get_ydata()), 25.0)]
    assert len(weir) == 1
    assert len(ax.patches) == 1  # the shaded band of the stages of the run
    assert ax.get_ylabel() == "Stage (m)"
    assert ax.get_xlabel() == "Volume (hm$^3$)"
    assert top.get_xlabel() == "Area (km$^2$)"
    notes = [text.get_text() for text in ax.texts]
    assert any("Lake LAKE1" in note and "20.00 to 31.00 m" in note for note in notes)
    labels = [text.get_text() for text in ax.get_legend().get_texts()]
    assert labels == ["volume, project abacus", "weir crest", "area, project abacus"]


def test_no_band_when_the_run_reached_one_stage(flat: Run):
    fig = lakes.lake_abacus(flat, lake=LAKE)
    assert len(fig.axes[0].patches) == 0  # one level reached: nothing to shade
    assert lakes.lake_abacus_table(flat, lake=LAKE).attrs["stage_range"] == (25.0, 25.0)


def test_the_lake_budget_table_gives_the_flows_their_signs_and_their_closure(run: Run):
    table = lakes.lake_budget_table(run, lake=LAKE)
    assert set(table["term"]) == set(STACKED)  # lake_bed_vertical_exchange is not stacked
    assert len(table) == len(STACKED) * 12
    outlet = table[table["term"] == "outlet_outflow"]
    assert np.allclose(outlet["flux"], FLOWS["outlet_outflow"])  # positive: it leaves the lake
    first = table[table["term"] == "rainfall"]
    assert np.allclose(first["stage"], 20.0 + np.arange(12))
    assert np.allclose(first["volume"], 1000.0 + 10.0 * np.arange(12))
    assert np.allclose(table["closure"], CLOSURE)  # -0.0015 m3/s at every period
    assert np.allclose(table["residual"], 0.0)  # the closure against -lake_storage
    assert table.attrs["lake"] == LAKE


def test_the_lake_budget_draws_the_stage_the_volume_and_the_flows_apart(run: Run):
    fig = lakes.lake_budget(run, lake=LAKE)
    assert len(fig.axes) == 3  # the stage, the volume and the flows on their own panels
    stage_ax, volume_ax, flows = fig.axes

    def drawn(patch):  # a step patch reads (edges, values), one edge more than values
        parts = [np.asarray(part, dtype=float) for part in patch.get_data()]
        return min(parts, key=lambda part: abs(part.size - 12))

    assert np.allclose(drawn(stage_ax.patches[0]), 20.0 + np.arange(12))  # the stage
    assert stage_ax.get_ylabel() == "Stage (m)"
    assert np.allclose(drawn(volume_ax.patches[0]), (1000.0 + 10.0 * np.arange(12)) / 1.0e6)
    assert volume_ax.get_ylabel() == "Volume (hm$^3$)"
    # one colour per flow: the stacked fills all differ, two per flow (above and below zero)
    assert len(flows.collections) == 2 * len(STACKED)
    assert len(
        {tuple(np.asarray(part.get_facecolor()).ravel()) for part in flows.collections}
    ) == len(STACKED)
    closure = [patch for patch in flows.patches if "sum of" in patch.get_label()]
    assert len(closure) == 1
    assert np.allclose(drawn(closure[0]), CLOSURE)
    # what leaves the lake is under zero, the outlet too
    reached = np.concatenate(
        [path.vertices[:, 1] for c in flows.collections for path in c.get_paths()]
    )
    assert reached.min() == pytest.approx(-(0.001 + 0.0005 + 0.0001 + 0.002))
    assert reached.max() == pytest.approx(0.001 + 0.0002 + 0.0003 + 0.0001 + 0.0005)
    assert flows.get_ylabel() == "Lake flows (m$^3$ s$^{-1}$)"
    assert "residual" in flows.get_title(loc="right")


def test_a_run_without_a_lake_is_refused(scratch_dir: Path):
    run = make_run(scratch_dir / "no_lake")
    with pytest.raises(DisplayError, match="no lake stage") as refused:
        lakes.lake_abacus(run)
    assert refused.value.code == "E700"


def test_an_unknown_lake_is_refused(run: Run):
    with pytest.raises(DisplayError, match="solved no lake 'NOPE'") as refused:
        lakes.lake_budget(run, lake="NOPE")
    assert refused.value.code == "E700"


def test_the_largest_lake_is_chosen_when_none_is_named(run: Run):
    assert lakes.lake_abacus_table(run).attrs["lake"] == OTHER  # full pool 9000 m3 against 900


def test_a_gone_abacus_file_is_refused_in_one_line(scratch_dir: Path):
    run = _lake_run(scratch_dir, "gone", lambda n: 20.0 + np.arange(n))
    gone = scratch_dir / "gone.csv"
    provenance = identity.provenance_of(run.path)
    provenance = {k: v for k, v in provenance.items() if k not in ("schema", "version")}
    provenance["inputs"] = [{"source": "lake_abacus_file", "path": str(gone)}]
    identity.write_provenance(run.path, provenance)
    with pytest.raises(DisplayError, match="not on disk") as refused:
        lakes.lake_abacus_table(run, lake=LAKE)
    assert refused.value.code == "E700"
    assert str(gone) in refused.value.message


def test_a_run_without_an_abacus_input_is_refused(scratch_dir: Path):
    run = _lake_run(scratch_dir, "no_abacus", lambda n: 20.0 + np.arange(n))
    provenance = identity.provenance_of(run.path)
    provenance = {k: v for k, v in provenance.items() if k not in ("schema", "version")}
    provenance["inputs"] = []
    identity.write_provenance(run.path, provenance)
    with pytest.raises(DisplayError, match="read no lake abacus") as refused:
        lakes.lake_abacus_table(run, lake=LAKE)
    assert refused.value.code == "E700"
