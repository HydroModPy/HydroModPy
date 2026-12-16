"""The ``overview`` step of a prepare run, and the inventory it seals.

The inventory has one row per family, per station and per well. Recharge is a mean
in mm/year, pumping in m3/s. The step does nothing without ``[overview]`` or before
the run is opened. With both, it writes ``data_inventory`` into the store and draws
the panels into ``runs/<run>/figures/``.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pyarrow as pa
import pytest

import hydromodpy.workflow.steps.overview as step_module
from hydromodpy.core.state.run_state import LoadedDataContext
from hydromodpy.results.storage.parquet_schemas import DATA_INVENTORY_SCHEMA
from hydromodpy.workflow.state import PipelineState
from hydromodpy.workflow.steps.overview import OverviewStep, inventory_rows


def _points(station: str, start: str, end: str, *, variable="discharge", source="hubeau"):
    return SimpleNamespace(
        station_id=station,
        variable=variable,
        source=source,
        unit="m3/s",
        data=None,
        location=SimpleNamespace(
            x=1.5, y=2.5, crs="EPSG:2154", metadata={"station_name": "Naizin"}
        ),
        date_start=pd.Timestamp(start),
        date_end=pd.Timestamp(end),
    )


def _recharge(unit: str, values: list[float]):
    data = pd.DataFrame(
        {"datetime": pd.date_range("2020-01-01", periods=len(values)), "value": values}
    )
    return SimpleNamespace(
        station_id="r",
        variable="recharge",
        source="synthetic",
        unit=unit,
        data=data,
        location=None,
        date_start=pd.Timestamp("2020-01-01"),
        date_end=pd.Timestamp("2020-01-02"),
    )


def _state(loaded: dict, *, types: list[str], sections: dict | None = None, wells=None):
    sinks = None if wells is None else SimpleNamespace(wells=wells)
    return SimpleNamespace(
        cfg=SimpleNamespace(
            data=SimpleNamespace(types=types, **(sections or {})),
            flow=SimpleNamespace(sinks_sources=sinks),
        ),
        loaded_data=LoadedDataContext(**loaded),
    )


def _by(rows: list[dict], kind: str) -> list[dict]:
    return [row for row in rows if row["row_kind"] == kind]


def test_station_rows_merge_records() -> None:
    wq = SimpleNamespace(
        points=[
            _points("WQ1", "2020-02-01", "2020-02-10", variable="nitrate"),
            _points("WQ1", "2020-01-01", "2020-03-01", variable="chloride"),
        ]
    )
    rows = inventory_rows(_state({"water_quality": wq}, types=["water_quality"]))

    (family,) = _by(rows, "family")
    (station,) = _by(rows, "station")
    assert (family["family"], family["records"]) == ("water_quality", 2)
    assert (station["item_id"], station["records"], station["name"]) == ("WQ1", 2, "Naizin")
    assert station["first"] == datetime(2020, 1, 1, tzinfo=UTC)
    assert station["last"] == datetime(2020, 3, 1, tzinfo=UTC)
    assert station["crs_epsg"] == 2154


def test_inventory_dates_are_the_measured_span_not_the_request() -> None:
    # Requested 2019-2025, measured from 2021-03-02 to 2021-03-04 with a gap at the end.
    station = _points("Q1", "2019-01-01", "2025-12-31")
    station.data = pd.DataFrame(
        {
            "datetime": pd.date_range("2021-03-02", periods=4),
            "value": [1.0, 2.0, 3.0, float("nan")],
        }
    )
    loaded = {"hydrometry": SimpleNamespace(points=[station], fields=[], all_records=[station])}
    window = SimpleNamespace(date_start="2019-01-01", date_end="2025-12-31", sources=[])
    rows = inventory_rows(_state(loaded, types=["hydrometry"], sections={"hydrometry": window}))

    for row in rows:
        assert row["first"] == datetime(2021, 3, 2, tzinfo=UTC), row["row_kind"]
        assert row["last"] == datetime(2021, 3, 4, tzinfo=UTC), row["row_kind"]


@pytest.mark.parametrize(
    ("unit", "values", "expected", "expected_unit"),
    [
        pytest.param("mm/day", [1.0, 1.0], 365.25, "mm/year", id="per-day-to-per-year"),
        pytest.param("mm/year", [200.0, 300.0], 250.0, "mm/year", id="kept-in-its-unit"),
    ],
)
def test_recharge_family_mean(unit, values, expected, expected_unit) -> None:
    loaded = {"recharge": SimpleNamespace(points=[_recharge(unit, values)], fields=[])}
    rows = inventory_rows(_state(loaded, types=["recharge"]))

    (family,) = _by(rows, "family")
    assert family["mean_value"] == pytest.approx(expected)
    assert family["unit"] == expected_unit
    assert _by(rows, "station") == []


def test_unloaded_family_has_no_records() -> None:
    rows = inventory_rows(_state({}, types=["hydrometry"]))

    assert [(r["family"], r["records"]) for r in rows] == [("hydrometry", 0)]


def test_unloaded_family_shows_the_window_it_asked_for() -> None:
    sections = {
        "piezometry": SimpleNamespace(date_start=None, date_end=None),
        "dem": SimpleNamespace(),
    }
    state = _state({}, types=["piezometry", "dem"], sections=sections)
    state.cfg.overview = SimpleNamespace(date_start="2018-01-01", date_end="2019-12-31")

    piezometry, dem = inventory_rows(state)

    assert (piezometry["first"], piezometry["last"]) == (
        datetime(2018, 1, 1, tzinfo=UTC),
        datetime(2019, 12, 31, tzinfo=UTC),
    )
    assert (dem["first"], dem["last"]) == (None, None)


def test_well_rows() -> None:
    wells = {
        "a": SimpleNamespace(
            location=SimpleNamespace(x=1.0, y=2.0), flux=[-0.1, -0.3], units="m3/s"
        ),
        "b": SimpleNamespace(location=None, flux=None, units="m3/s"),
    }
    rows = inventory_rows(_state({}, types=[], wells=wells))

    family = _by(rows, "family")[0]
    assert (family["family"], family["records"]) == ("pumping", 2)
    assert family["mean_value"] == pytest.approx(0.2)
    well_a, well_b = _by(rows, "well")
    assert (well_a["item_id"], well_a["x"], well_a["mean_value"]) == ("a", 1.0, pytest.approx(-0.2))
    assert (well_b["x"], well_b["mean_value"]) == (None, None)


def test_rows_fit_the_schema() -> None:
    wq = SimpleNamespace(points=[_points("H1", "2020-01-01", "2020-01-02")])
    wells = {"a": SimpleNamespace(location=None, flux=-1.0, units="m3/s")}
    rows = inventory_rows(_state({"hydrometry": wq}, types=["hydrometry"], wells=wells))

    table = pa.Table.from_pylist(
        [{**row, "sim_id": "s"} for row in rows], schema=DATA_INVENTORY_SCHEMA
    )

    key = [(r["row_kind"], r["family"], r["source"], r["item_id"]) for r in table.to_pylist()]
    assert len(key) == len(set(key)) == 4
    assert set(DATA_INVENTORY_SCHEMA.names) == {"sim_id", *rows[0]}


def test_the_record_of_the_last_load_is_no_family() -> None:
    state = _state({"loaded_plan_types": ("dem",)}, types=[])

    assert inventory_rows(state) == []


def _ctx(tmp_path: Path, *, overview: object | None) -> SimpleNamespace:
    setup = SimpleNamespace(
        workspace="ws", geographic="geo", geographic_features="features", domain_geographic=None
    )
    cfg = SimpleNamespace(
        overview=overview,
        data=SimpleNamespace(types=["dem"]),
        flow=SimpleNamespace(sinks_sources=None),
    )
    return SimpleNamespace(
        cfg=cfg,
        config_path=tmp_path / "card.toml",
        setup=setup,
        loaded_data=LoadedDataContext(dem="a DEM"),
        run_dir=tmp_path / "runs" / "card",
        sim_id="sim",
    )


def _play(ctx: SimpleNamespace) -> PipelineState:
    return OverviewStep().run(PipelineState(run_id="r", data={"ctx": ctx}))


@pytest.fixture
def drawn(monkeypatch: pytest.MonkeyPatch) -> dict:
    seen: dict = {"views": []}

    class _Store:
        def write_view(self, sim_id, name, rows):
            seen["views"].append((sim_id, name, rows))

    @contextmanager
    def store(ctx):
        yield _Store()

    def draw(state, rows, *, output_dir):
        seen["state"], seen["output_dir"] = state, output_dir
        return [output_dir / "map_dem.png"]

    monkeypatch.setattr(step_module, "run_store", store)
    monkeypatch.setattr(step_module, "run_is_persisted", lambda ctx: True)
    monkeypatch.setattr("hydromodpy.display.overview.report.generate_overview_report", draw)
    return seen


def test_the_step_seals_the_inventory_and_draws_in_the_run(tmp_path: Path, drawn: dict) -> None:
    ctx = _ctx(tmp_path, overview=SimpleNamespace(name="valley"))

    state = _play(ctx)

    ((sim_id, name, rows),) = drawn["views"]
    assert (sim_id, name) == ("sim", "data_inventory")
    assert [(row["family"], row["records"]) for row in rows] == [("dem", 1)]
    assert drawn["output_dir"] == ctx.run_dir / "figures"
    assert drawn["state"].geographic == "geo"
    assert drawn["state"].loaded_data is ctx.loaded_data
    assert state.get("overview_panels") == [ctx.run_dir / "figures" / "map_dem.png"]
    assert state.step_name == "overview"


def test_the_step_does_nothing_without_overview(tmp_path: Path, drawn: dict) -> None:
    state = _play(_ctx(tmp_path, overview=None))

    assert drawn["views"] == []
    assert "output_dir" not in drawn
    assert state.get("overview_panels") == []


def test_the_step_does_nothing_before_the_run_is_opened(
    tmp_path: Path, drawn: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(step_module, "run_is_persisted", lambda ctx: False)

    _play(_ctx(tmp_path, overview=SimpleNamespace(name="valley")))

    assert drawn["views"] == []


def test_a_resumed_run_passes_the_card(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, overview=SimpleNamespace(name="valley"))
    prior = PipelineState(run_id="r", step_index=4, data={"ctx": ctx})

    state = OverviewStep().rebuild_state(prior_state=prior, workspace=tmp_path, run_id="r")

    assert (state.step_index, state.step_name) == (5, "overview")
    assert state.get("ctx") is ctx


def test_the_page_is_written_from_the_sealed_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict = {}

    def pages(directory, **kwargs):
        seen.update(directory=directory, **kwargs)
        index = directory / "index.html"
        index.parent.mkdir(parents=True)
        index.write_text("<html></html>", encoding="utf-8")
        return index

    monkeypatch.setattr("hydromodpy.display.report.engine.write_pages", pages)
    monkeypatch.setattr("hydromodpy.display.report.pages.overview_blocks", lambda run: ["block"])
    monkeypatch.setattr(
        "hydromodpy.results.run.view.open_run_dir", lambda path: SimpleNamespace(name="card")
    )

    index = step_module.write_overview_page(tmp_path / "card")

    assert index == tmp_path / "card" / "report" / "index.html"
    assert (seen["title"], seen["subtitle"], seen["blocks"]) == (
        "card",
        "Catchment data view",
        ["block"],
    )
