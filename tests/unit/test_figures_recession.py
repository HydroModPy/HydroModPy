"""Unit tests for `hydromodpy.figures.recessions`: Brutsaert-Nieber cloud, fits and figure.

First checks the analytical laws on closed-form series (exponential reservoir b = 1, late-time
Boussinesq b = 3/2, dry-period recharge filter and 5% lower envelope). Then builds a small
sealed run with known discharge, recharge, K, Sy and stream length to verify `recession_table`
in SI and the lines, axes, units and refusals of `recession`.
"""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Annotated, get_args, get_origin

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
from pydantic import Field, create_model
from shapely.geometry import LineString

from hydromodpy.errors import DisplayError, NotFoundError
from hydromodpy.figures.recessions import (
    FIGURES,
    SECONDS_PER_DAY,
    brutsaert_nieber_coefficient,
    fit_recession,
    recession,
    recession_cloud,
    recession_table,
)
from hydromodpy.io import atomic_write_text
from hydromodpy.options import Options
from hydromodpy.runs import folder, identity
from hydromodpy.runs.run import Run
from hydromodpy.runs.run import open as open_run
from hydromodpy.runs.zarr_store import FolderStore, write_layer
from tests.unit.run_folders import CONFIG, N_CELLS, grid_of


def _make_recession_run(
    root: Path,
    *,
    name: str = "recession_demo",
    n_days: int = 40,
    wet_days: int = 5,
    use_constant_head: bool = False,
    with_observed: bool = True,
    with_streams: bool = True,
    stream_end: float = 5.0,
    conductivity: tuple[float, ...] = (1.0e-4,),
    head: float = 50.0,
) -> Run:
    """Sealed daily run following exact late-time Boussinesq recession after `wet_days`."""
    from pyproj import CRS

    from hydromodpy.mesh.layout import DIMENSIONS as MESH_DIMENSIONS
    from hydromodpy.mesh.layout import ugrid, ugrid_attrs

    run_folder = folder.open_run(root, name)
    path = run_folder.path
    atomic_write_text(path / "config.toml", CONFIG)
    grid = grid_of()
    store = FolderStore(
        path, run_folder.run_id, n_cells=N_CELLS, n_layers=len(conductivity), precision="exact"
    )

    crs = CRS.from_user_input(grid.crs)
    cf = dict(crs.to_cf()) | {"crs_wkt": crs.to_wkt(), "epsg_code": crs.to_epsg()}
    store.write_array("crs", np.zeros((), dtype="int32"), (), cf)

    arrays = ugrid(grid, crs_variable=False)
    attrs = ugrid_attrs(grid, crs_variable=True)
    group_attrs = attrs.pop("mesh")
    store.root().attrs.update(
        {
            "mesh_engine": group_attrs["engine"],
            "start_index": 0,
            "n_nodes": int(group_attrs["n_nodes"]),
            "structured_shape": [5, 4],
        }
    )
    store.write_array("mesh", arrays.pop("topology"), (), attrs.pop("topology"))
    for array_name, values in arrays.items():
        store.write_array(
            array_name, values, MESH_DIMENSIONS.get(array_name, ()), dict(attrs.get(array_name, {}))
        )

    start = np.datetime64("2002-01-01", "s").astype("int64")
    starts = start + np.arange(n_days, dtype=np.int64) * int(SECONDS_PER_DAY)
    ends = starts + int(SECONDS_PER_DAY)
    store.write_time(ends, np.column_stack([starts, ends]), np.zeros(n_days, dtype=np.int8))

    store.write_field("cell_area", np.full(N_CELLS, 100.0))
    store.write_field("catchment_fraction", np.ones(N_CELLS))
    layers = len(conductivity)
    store.write_field("cell_activity", np.ones((layers, N_CELLS), dtype=np.int8))
    # a top layer of 2 m over layers of 8 m, under a ground at 50 m
    top = np.tile(
        (50.0 - np.arange(layers) * 2.0 - np.maximum(np.arange(layers) - 1, 0) * 6.0)[:, None],
        N_CELLS,
    )
    thick = np.where(np.arange(layers) == 0, 2.0, 8.0)[:, None]
    store.write_field("layer_top", top)
    store.write_field("layer_bottom", top - thick)
    store.write_field("head", np.full((n_days, layers, N_CELLS), head))
    store.write_field("ground_altitude", np.full(N_CELLS, 50.0))
    store.write_field("hydraulic_conductivity", np.tile(np.array(conductivity)[:, None], N_CELLS))
    store.write_field("specific_yield", np.full((layers, N_CELLS), 0.05))
    store.write_array(
        "descent_basin",
        np.ones(N_CELLS, dtype=np.int8),
        ("face",),
        {"basin_rule": "within_polygon"},
    )

    # Exact Boussinesq decay Q(t) = Q0 / (1 + c * t)^2 on dry days.
    t_days = np.arange(n_days, dtype=float)
    q = 2.0 / (1.0 + 0.05 * t_days) ** 2
    rch_flux = np.where(
        t_days < wet_days, 2.0e-4, 0.0
    )  # m3/s over 2000 m2 -> 0.1e-6 m/s on wet days
    times = pd.to_datetime(ends, unit="s", utc=True)

    budget_rows = [
        pd.DataFrame(
            {
                "timestep": np.arange(n_days),
                "zone_id": "catchment",
                "term": "budget_recharge",
                "flux_in": rch_flux,
                "flux_out": 0.0,
                "unit": "m3 s-1",
            }
        )
    ]
    if use_constant_head:
        budget_rows.append(
            pd.DataFrame(
                {
                    "timestep": np.arange(n_days),
                    "zone_id": "catchment",
                    "term": "budget_constant_head",
                    "flux_in": 0.0,
                    "flux_out": q,
                    "unit": "m3 s-1",
                }
            )
        )
        q_ts = np.zeros(n_days)
    else:
        q_ts = q
    store.write_table("budgets", pd.concat(budget_rows, ignore_index=True))
    store.write_table(
        "timeseries",
        pd.DataFrame(
            {
                "station_id": ["catchment"] * n_days,
                "variable": ["discharge"] * n_days,
                "source": ["model"] * n_days,
                "component": [""] * n_days,
                "timestep": np.arange(n_days),
                "time": times,
                "value": q_ts,
                "unit": ["m3 s-1"] * n_days,
            }
        ),
    )
    if with_observed:
        # Observed discharge decays exponentially (b = 1) with tau = 20 days.
        q_obs = 1.5 * np.exp(-t_days / 20.0)
        mid = pd.to_datetime(starts + int(SECONDS_PER_DAY // 2), unit="s", utc=True)
        store.write_table(
            "records",
            pd.DataFrame(
                {
                    "variable": "discharge",
                    "station_id": "G1",
                    "time": mid,
                    "value": q_obs,
                    "unit": "m3 s-1",
                    "source": "observed",
                    "x": 5.0,
                    "y": 5.0,
                }
            ),
        )
    if with_streams:
        write_layer(
            path,
            "stream_network_observed",
            gpd.GeoDataFrame(
                {"FID": [1], "STRM_VAL": [1.0]},
                geometry=[LineString([(5.0, 45.0), (5.0, stream_end)])],  # 40 m inside the mesh
                crs="EPSG:2154",
            ),
        )
    identity.write_provenance(path, {"origin": "test", "inputs": [], "chain": None})
    folder.seal(run_folder)
    return open_run(path)


# -- analytical science checks ----------------------------------------------------------------


def test_brutsaert_nieber_coefficient_matches_formula_and_bank_scaling():
    k, sy, length, area = 5.0e-5, 0.05, 45_630.0, 64.63e6
    expected = 4.804 * (k**0.5) * length / (sy * area**1.5)
    two_banks = brutsaert_nieber_coefficient(k=k, sy=sy, stream_length=length, area=area, sides=2)
    one_bank = brutsaert_nieber_coefficient(k=k, sy=sy, stream_length=length, area=area, sides=1)
    assert two_banks == pytest.approx(expected)
    assert one_bank == pytest.approx(0.5 * two_banks)


def test_recession_cloud_and_fit_recover_linear_and_boussinesq_exponents():
    t_s = np.arange(40, dtype=float) * SECONDS_PER_DAY
    # Exponential decay Q(t) = Q0 exp(-t / tau) has exact slope b = 1.
    tau_s = 25.0 * SECONDS_PER_DAY
    q_lin = 3.0 * np.exp(-t_s / tau_s)
    flow, rate, _, _ = recession_cloud(q_lin, t_s, max_recharge_m_s=None)
    a_fit, b_fit, a_env = fit_recession(flow, rate)
    assert b_fit == pytest.approx(1.0, abs=1e-6)
    assert a_env == pytest.approx(a_fit, rel=1e-6)

    # Non-linear Boussinesq late time Q(t) = Q0 / (1 + c t)^2 has exact slope b = 3/2.
    c = 0.02 / SECONDS_PER_DAY
    q_bous = 4.0 / (1.0 + c * t_s) ** 2
    flow_b, rate_b, _, _ = recession_cloud(q_bous, t_s, max_recharge_m_s=None)
    a_b, b_b, _ = fit_recession(flow_b, rate_b)
    expected_a = 2.0 * c / (4.0**0.5)
    assert b_b == pytest.approx(1.5, abs=1e-3)
    assert a_b == pytest.approx(expected_a, rel=1e-3)


def test_recession_cloud_filters_wet_steps_and_lower_envelope_sits_below_fit():
    t_s = np.arange(10, dtype=float) * SECONDS_PER_DAY
    q = 2.0 * np.exp(-t_s / (10.0 * SECONDS_PER_DAY))
    rch = np.array([1e-7, 1e-7, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
    dry_q, _, dry_r, idx = recession_cloud(q, t_s, rch, max_recharge_m_s=0.0)
    # Steps 0->1 and 1->2 touch a wet step, so only steps 2..8 remain (7 steps).
    assert idx.tolist() == [2, 3, 4, 5, 6, 7, 8]
    assert np.all(dry_r == 0.0)
    assert dry_q.size == 7

    # With vertical scatter, the 5% lower envelope sits strictly below the OLS fit.
    q_pts = np.geomspace(0.1, 10.0, 40)
    factors = np.linspace(0.5, 2.0, 40)
    a_fit, _, a_env = fit_recession(q_pts, 1e-6 * q_pts**1.5 * factors)
    assert a_env < a_fit
    assert fit_recession(q_pts[:2], q_pts[:2]) is None


# -- table and figure on a small sealed run ---------------------------------------------------


def test_recession_table_in_si_filters_dry_periods_and_reads_observed(scratch: Path):
    run = _make_recession_run(scratch, n_days=30, wet_days=5)
    table = recession_table(run, max_recharge=0.0)
    assert list(table.columns) == ["source", "time", "discharge", "recession_rate", "recharge"]
    sim = table[table["source"] == "simulated"]
    obs = table[table["source"] == "observed"]
    # Wet days 0..4 exclude transitions 0->1 .. 4->5, leaving transitions 5..28 (24 steps).
    assert len(sim) == 24
    assert len(obs) == 24
    assert np.all(sim["recharge"].to_numpy() == 0.0)

    # First dry transition is day 5 -> day 6, checked by hand in SI (m3 s-1 and m3 s-2).
    q5, q6 = 2.0 / (1.0 + 0.05 * 5) ** 2, 2.0 / (1.0 + 0.05 * 6) ** 2
    assert sim["discharge"].iloc[0] == pytest.approx(0.5 * (q5 + q6))
    assert sim["time"].iloc[0] == pd.Timestamp("2002-01-07 12:00")  # between the ends of the two
    assert sim["recession_rate"].iloc[0] == pytest.approx((q5 - q6) / SECONDS_PER_DAY)

    # Relaxing max_recharge=None keeps all 29 falling steps.
    all_steps = recession_table(run, max_recharge=None)
    assert len(all_steps[all_steps["source"] == "simulated"]) == 29


def test_recession_table_auto_reads_constant_head_for_hillslope(scratch: Path):
    run = _make_recession_run(
        scratch,
        name="hillslope",
        n_days=25,
        wet_days=3,
        use_constant_head=True,
        with_observed=False,
    )
    table = recession_table(run, outflow="auto", max_recharge=0.0)
    assert table.attrs["outflow"] == "constant_head"
    assert len(table) == 21
    trimmed = recession_table(run, outflow="auto", max_recharge=0.0, skip=5)
    assert len(trimmed) == 19


def test_recession_figure_axes_labels_and_boussinesq_line(scratch: Path):
    run = _make_recession_run(scratch, name="fig_run", n_days=35, wet_days=5)
    fig = recession(run, max_recharge=0.0)
    assert len(fig.axes) == 1
    ax = fig.axes[0]
    assert ax.get_xscale() == "log"
    assert ax.get_yscale() == "log"
    assert "m$^3$ s$^{-1}$" in ax.get_xlabel()
    assert "day$^{-1}$" in ax.get_ylabel()

    # Check plotted theoretical line against hand calculation (K=1e-4, Sy=0.05, L=40 m, A=2000 m2).
    a_si = brutsaert_nieber_coefficient(k=1.0e-4, sy=0.05, stream_length=40.0, area=2000.0, sides=2)
    by_label = {line.get_label(): line for line in ax.get_lines()}
    theory_line = next(
        line for label, line in by_label.items() if label.startswith("Brutsaert-Nieber (2 banks")
    )
    x_data, y_data = theory_line.get_xdata(), theory_line.get_ydata()
    np.testing.assert_allclose(y_data, a_si * SECONDS_PER_DAY * x_data**1.5)
    # the coefficient is written in m and days, whatever the axes: m^-3/2 s^-1/2 to day^-1/2
    assert f"a = {a_si * 86_400.0**0.5:.2e} m" in theory_line.get_label()
    assert any("lower envelope" in label for label in by_label)
    assert any("b = 3 (" in label for label in by_label)
    assert any("b = 3/2" in label for label in by_label)
    assert any("b = 1 (" in label for label in by_label)


def test_recession_figure_notes_missing_stream_length(scratch: Path):
    run = _make_recession_run(scratch, name="no_stream", n_days=25, wet_days=3, with_streams=False)
    fig = recession(run, max_recharge=0.0)
    notes = [text.get_text() for text in fig.axes[0].texts]
    assert any("No theoretical line: missing stream length." in text for text in notes)


# -- refusals and options contract ------------------------------------------------------------


def test_recession_refusals(scratch: Path):
    all_wet = _make_recession_run(scratch, name="all_wet", n_days=10, wet_days=10)
    with pytest.raises(DisplayError) as exc:
        recession_table(all_wet, max_recharge=0.0)
    assert exc.value.code == "E700"
    assert "max_recharge" in str(exc.value)
    with pytest.raises(DisplayError, match="give a length"):
        recession(all_wet, max_recharge=None, stream_length=-5.0)
    strip = _make_recession_run(scratch, name="strip", use_constant_head=True, with_observed=False)
    with pytest.raises(DisplayError, match="no gauge measures it"):
        recession_table(strip, station="G1")
    with pytest.raises(NotFoundError, match="gauged has G1"):
        recession_table(_make_recession_run(scratch, name="gauged"), station="G9")

    with pytest.raises(DisplayError) as exc:
        recession_table(all_wet, skip=-1)
    assert exc.value.code == "E700"

    short = _make_recession_run(scratch, name="short", n_days=2, wet_days=0)
    with pytest.raises(DisplayError) as exc:
        recession_table(short)
    assert exc.value.code == "E700"


def test_the_title_says_when_no_recharge_filters_the_steps(scratch: Path):
    run = _make_recession_run(scratch, name="no_budget")
    (run.path / "tables" / "budgets.parquet").unlink()
    fig = recession(open_run(run.path))
    assert fig.axes[0].get_title(loc="right") == "all falling steps"


def test_recession_signature_builds_options_model():
    assert set(FIGURES) == {"recession"}
    first, *rest = inspect.signature(recession, eval_str=True).parameters.values()
    assert first.name == "run"
    fields = {}
    for opt in rest:
        kind, says = opt.annotation, ""
        if get_origin(kind) is Annotated:
            kind, says, *_ = get_args(kind)
        default = ... if opt.default is inspect.Parameter.empty else opt.default
        fields[opt.name] = (kind, Field(default, description=says))
    create_model("RecessionOpts", __base__=Options, **fields)()


def _theory_label(run: Run) -> str:
    lines = recession(run, max_recharge=None).axes[0].get_lines()
    return next(line.get_label() for line in lines if line.get_label().startswith("Brutsaert"))


def _written(k: float, length: float = 40.0) -> str:
    a = brutsaert_nieber_coefficient(k=k, sy=0.05, stream_length=length, area=2000.0, sides=2)
    return f"a = {a * 86_400.0**0.5:.2e} m"


def test_k_is_the_mean_over_the_saturated_volume(scratch: Path):
    # 2 m of 1e-4 over 8 m of 1e-6, and a head 1 m under the ground: 1 m and 8 m of water
    run = _make_recession_run(scratch, name="two_k", conductivity=(1.0e-4, 1.0e-6), head=49.0)
    assert _written((1.0 * 1.0e-4 + 8.0 * 1.0e-6) / 9.0) in _theory_label(run)


def test_the_stream_length_is_the_one_inside_the_catchment(scratch: Path):
    run = _make_recession_run(scratch, name="long_stream", stream_end=-500.0)
    low = grid_of().vertices[:, 1].min()
    assert _written(1.0e-4, 45.0 - low) in _theory_label(run)


def test_two_gauges_and_no_station_are_refused(scratch: Path):
    run = _make_recession_run(scratch, name="two_gauges")
    records = run.table("records")
    both = pd.concat([records, records.assign(station_id="G2")]).drop(
        columns="run_id", errors="ignore"
    )
    (run.path / "tables" / "records.parquet").unlink()
    FolderStore(run.path, run.run_id, n_cells=N_CELLS, n_layers=1, precision="exact").write_table(
        "records", both
    )
    with pytest.raises(NotFoundError, match="at which station. two_gauges has G1, G2"):
        recession_table(run)
    assert set(recession_table(run, station="G2")["source"]) == {"simulated", "observed"}


def test_a_stretch_drawn_twice_is_counted_once(scratch: Path):
    run = _make_recession_run(scratch, name="twice", with_streams=False)
    line = LineString([(5.0, 45.0), (5.0, 5.0)])  # 40 m
    write_layer(
        run.path,
        "stream_network_observed",
        gpd.GeoDataFrame({"FID": [1, 2]}, geometry=[line, line], crs="EPSG:2154"),
    )
    assert _written(1.0e-4, 40.0) in _theory_label(open_run(run.path))
