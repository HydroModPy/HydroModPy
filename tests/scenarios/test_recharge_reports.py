"""The recharge sections of a project reach the run: closure, weather formula, estimates.

A 1 km2 synthetic catchment, two years of daily weather and gauge written as chronicles.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import asdict
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from hydromodpy.call import Call
from hydromodpy.config.load import load
from hydromodpy.data.source import Loaded, Record
from hydromodpy.io import write_document
from hydromodpy.model.climate import scaled
from hydromodpy.model.estimates import RechargeEstimatesOptions
from hydromodpy.model.soil import compute_soil
from hydromodpy.model.soil_options import SoilOptions
from hydromodpy.pipeline.data import DataStep, computed_etp, data_of
from hydromodpy.pipeline.estimates import estimates_report, soil_report
from hydromodpy.pipeline.mesh import mesh_of
from hydromodpy.pipeline.run import model_of, run, solver_of
from hydromodpy.pipeline.site import site_of
from hydromodpy.terrain.dem import Raster

PROJECT = Path(__file__).parent / "projects" / "demo_mf6.toml"
AREA_KM2 = 1.0
DAYS = pd.date_range("2000-01-01", "2001-12-31", freq="D")
RAIN_MM_DAY, TEMPERATURE_C = 2.0, 10.0

METHODS = ["turc", "guttman_zuckerman", "kessler", "wallingford", "chapman_maxwell"]
METHODS += ["eckhardt", "wtf", "closing_factor"]


def chronicle(root: Path, variable: str, unit: str, values: np.ndarray) -> str:
    folder = root / "inputs" / variable
    folder.mkdir(parents=True)
    (folder / f"{variable}_file_LOC.csv").write_text(f"id,x,y,unit\nA,500,500,{unit}\n")
    frame = pd.DataFrame({"datetime": DAYS.strftime("%Y-%m-%d"), "value": values})
    frame.to_csv(folder / f"{variable}_file_A.csv", index=False)
    source = f'source = "file"\npath = "{folder}"\nstation_ids = ["A"]'
    return f"[[data.{variable}.sources]]\n{source}\n"


def gauge_discharge() -> np.ndarray:
    """A sawtooth in m3/s: a peak every 20 days, then an exponential recession."""
    return 0.008 + 0.02 * np.exp(-(np.arange(DAYS.size) % 20) / 5.0)


def project(root: Path, data: str, extra: str = "", recharge_values: bool = False):
    """The demo, steady over 2000-2001, with the given `[data]` sections."""
    text = PROJECT.read_text()
    text = text.replace("end_datetime = 2000-12-31", "end_datetime = 2001-12-31")
    text = text.replace('step_value = 1\nstep_unit = "year"', 'step_value = "2 year"')
    text = text.replace("[data]\ntypes = []", data)
    if not recharge_values:
        text = text.replace('values = 0.8\nunits = "mm/day"\n', "")
    path = root / "project.toml"
    path.write_text(text + extra)
    return load(path)


def loaded_data(root: Path, config):
    call = Call.local(root)
    return data_of(config, site_of(config.geographic, config.data, call), call)


def forcing_sections(root: Path, types: list[str]) -> str:
    rain = np.full(DAYS.size, RAIN_MM_DAY)
    written = {
        "precipitation": lambda: chronicle(root, "precipitation", "mm/day", rain),
        "temperature": lambda: chronicle(
            root, "temperature", "degC", np.full(DAYS.size, TEMPERATURE_C)
        ),
        "runoff": lambda: chronicle(root, "runoff", "mm/day", 0.1 + 0.1 * (DAYS.month < 4)),
        "hydrometry": lambda: chronicle(root, "hydrometry", "m3/s", gauge_discharge()),
        "recharge": lambda: '[[data.recharge.sources]]\nsource = "synthetic"\nvalues = [1.5]\n',
    }
    listed = ", ".join(f'"{name}"' for name in types)
    return f"[data]\ntypes = [{listed}]\n" + "".join(written[name]() for name in types)


def test_a_written_closure_factor_multiplies_recharge_and_runoff_exactly(scratch):
    data = forcing_sections(scratch, ["recharge", "runoff"])
    plain = loaded_data(scratch, project(scratch, data))
    with pytest.warns(UserWarning, match="F = 0.8"):
        closed = loaded_data(
            scratch, project(scratch, data + "[data.volume_closure]\nfactor = 0.8\n")
        )
    for variable in ("recharge", "runoff"):
        before = plain.loaded[variable].records[0].values
        np.testing.assert_array_equal(closed.loaded[variable].records[0].values, 0.8 * before)
    assert closed.closure.factor == 0.8


def test_a_gauge_closure_gives_the_water_the_volume_of_the_gauge(scratch):
    data = forcing_sections(scratch, ["recharge", "runoff", "hydrometry"])
    step = loaded_data(
        scratch, project(scratch, data + '[data.volume_closure]\nfactor = "gauge"\n')
    )
    water = sum(step.loaded[v].records[0].values for v in ("recharge", "runoff"))
    gauge_mm_day = gauge_discharge() * 86400 * 1000 / (AREA_KM2 * 1e6)
    assert water.mean() == pytest.approx(gauge_mm_day.mean(), rel=1e-12)
    assert step.closure.n_days == DAYS.size


def model_and_step(root: Path, config):
    call = Call.local(root)
    site = site_of(config.geographic, config.data, call)
    name, options = solver_of(config)
    grid = mesh_of(config.mesh, config.geographic, site, call)
    step = data_of(config, site, call)
    return model_of(config, call, site, grid, name, options, step), step


def test_the_turc_formula_gives_the_steady_rate_of_the_yearly_means(scratch):
    data = forcing_sections(scratch, ["precipitation", "temperature"])
    data = data.replace('types = ["', 'types = ["recharge", "', 1)
    model, _ = model_and_step(
        scratch, project(scratch, data + '[data.recharge]\nformula = "turc"\n')
    )
    # Turc (1954) on each year, both years having the same daily weather
    capacity = 300 + 25 * TEMPERATURE_C + 0.05 * TEMPERATURE_C**3
    yearly = []
    for days in (366, 365):
        rain = RAIN_MM_DAY * days
        yearly.append(rain * (1 - 1 / np.sqrt(0.9 + (rain / capacity) ** 2)))
    rate = np.mean(yearly) / 365.25 / 1000 / 86400
    np.testing.assert_allclose(model.recharge, rate, rtol=1e-12)


def test_the_estimates_give_each_method_and_change_nothing_in_the_model(scratch):
    types = ["precipitation", "temperature", "hydrometry"]
    data = forcing_sections(scratch, types)
    plain, _ = model_and_step(scratch, project(scratch, data, recharge_values=True))
    shutil.rmtree(scratch / "inputs")
    data = forcing_sections(scratch, types)
    listed = ", ".join(f'"{name}"' for name in METHODS if name != "wtf")
    section = f"[recharge_estimates]\nenabled = true\nmethods = [{listed}]\n"
    config = project(scratch, data, section, recharge_values=True)
    compared, _ = model_and_step(scratch, config)
    np.testing.assert_equal(asdict(compared), asdict(plain))

    result = run(config, scratch)
    report = json.loads((result.folder / "recharge_estimates.json").read_text())
    given = {row["method"] for row in report["rows"]}
    assert given | set(report["skipped"]) == set(METHODS) - {"wtf"}
    # the demo writes its recharge by hand: no daily water of the run to close
    assert set(report["skipped"]) == {"closing_factor"}


def test_the_closure_scales_grids_and_rasters_and_leaves_nodata():
    flux = xr.Dataset(
        {"recharge": (("time", "y", "x"), np.ones((2, 1, 1))), "crs": ((), 0)},
        attrs={"crs": "EPSG:2154"},
    )
    raster = Raster(np.array([[2.0, -9999.0]]), (1.0, 0, 0, 0, -1.0, 0), "EPSG:2154", -9999.0)
    out = scaled(Loaded("recharge", fields=(flux,), rasters=(raster,)), 0.5)
    np.testing.assert_array_equal(out.fields[0]["recharge"].values, 0.5)
    assert out.fields[0]["crs"].item() == 0 and out.fields[0].attrs["crs"] == "EPSG:2154"
    np.testing.assert_array_equal(out.rasters[0].values, [[1.0, -9999.0]])


def soil_and_gauge():
    """Three wet-winter, dry-summer years of one soil column, and the gauge it would give."""
    days = pd.date_range("2000-01-01", "2002-12-31")
    season = np.cos(2 * np.pi * np.arange(days.size) / 365.25)
    rain = np.random.default_rng(1).exponential(2.5, days.size) * (1 + 0.5 * season)
    soil = compute_soil(
        rain[:, None, None],
        (2.0 - 1.5 * season)[:, None, None],
        SoilOptions(method="fao56", ru=120.0, kc=1.0),
        days.values,
        np.array([0.0]),
        np.array([0.0]),
        "EPSG:2154",
        bbox=(-500.0, -500.0, 500.0, 500.0),
    )
    water = (soil.fluxes.recharge + soil.fluxes.runoff)[:, 0]
    discharge = water * AREA_KM2 * 1e6 / 1000 / 86400 + 1e-6
    gauge = Record(days.values.astype("datetime64[s]"), discharge, "m3/s", "test", station_id="A")
    return soil, Loaded("hydrometry", records=(gauge,))


def test_the_soil_report_reads_the_gauge(scratch):
    soil, hydrometry = soil_and_gauge()
    report = soil_report(soil, {"hydrometry": hydrometry}, AREA_KM2)
    assert report["gauge"]["station"] == "A"
    assert report["ru_closing"]["ru_mm"] == pytest.approx(120.0, abs=2.0)
    assert 0.0 <= report["infiltration_ratio"]["ratio"] <= 1.0
    write_document(scratch / "soil.json", report, "hydromodpy.soil_budget", "1.0")


def test_a_soil_run_compares_the_laws_and_the_set_aside_products(scratch):
    soil, hydrometry = soil_and_gauge()
    data = forcing_sections(scratch, ["recharge"])
    config = project(scratch, data)
    options = RechargeEstimatesOptions(
        enabled=True, methods=["wallingford"], soil_methods="all", compare_loaded=True
    )
    aside = loaded_data(scratch, config).loaded["recharge"]
    step = DataStep({"hydrometry": hydrometry}, None, compared={"recharge": aside})
    site = site_of(config.geographic, config.data, Call.local(scratch))
    report = estimates_report(options, config, site, step, None, soil)
    given = {row["method"] for row in report["rows"]}
    assert given >= {"wallingford", "run", "synthetic", "water_balance"}
    assert given | set(report["skipped"]) >= {"fao56", "thornthwaite", "dingman"}
    write_document(scratch / "rows.json", report, "hydromodpy.recharge_estimates", "1.0")


def test_compare_loaded_sets_the_loaded_water_aside(scratch):
    data = forcing_sections(scratch, ["recharge", "runoff"])
    config = project(scratch, data)
    section = RechargeEstimatesOptions(enabled=True, methods=["turc"], compare_loaded=True)
    # the section is refused outside a soil run at load time: set it on the loaded project
    step = loaded_data(scratch, config.model_copy(update={"recharge_estimates": section}))
    assert not {"recharge", "runoff"} & set(step.loaded)
    assert set(step.compared) == {"recharge", "runoff"}


def test_a_scenario_gives_the_recharge_its_mean_year(scratch):
    """1 mm/day in 2000 and 3 in 2001: 2 every day, but in February, with 29 days then 28."""
    data = forcing_sections(scratch, ["runoff"]).replace('"runoff"]', '"runoff", "recharge"]')
    data += chronicle(scratch, "recharge", "mm/day", np.where(DAYS.year == 2000, 1.0, 3.0))
    config = project(scratch, data, "[flow.sinks_sources.recharge.scenario]\nrepeat = 0\n")
    recharge = loaded_data(scratch, config).loaded["recharge"].records[0]
    february = (29 * 1.0 + 28 * 3.0) / 57
    np.testing.assert_allclose(recharge.values, np.where(DAYS.month == 2, february, 2.0))


def test_a_formula_etp_keeps_every_grid_of_the_temperature():
    stamps = DAYS[:3].to_numpy()
    grids = tuple(
        xr.Dataset(
            {"temperature": (("time", "y", "x"), np.full((3, 2, 2), warm))},
            coords={"time": stamps, "y": [6.8e6, 6.801e6], "x": [3.5e5, 3.51e5]},
            attrs={"crs": "EPSG:2154"},
        )
        for warm in (5.0, 15.0)
    )
    etp = computed_etp(Loaded("temperature", fields=grids), "oudin")
    cold, warm = (float(field["etp"].mean()) for field in etp.fields)
    assert 0.0 < cold < warm
