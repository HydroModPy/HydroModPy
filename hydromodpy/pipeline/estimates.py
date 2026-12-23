"""What the run says of its recharge, kept in the `reports` of its provenance.

`volume_closure` says which factor scaled the forcing and why. `soil_budget` (a run with a soil)
holds the yearly water budget, the recharge for other capacities, the gauged discharge, the capacity
that closes the budget and the infiltration ratio the gauge suggests. `recharge_estimates` holds one
row per method, year or month, and why a method gave none. The model reads none of them.
"""

from __future__ import annotations

from dataclasses import asdict

import numpy as np

from hydromodpy.data.source import Loaded
from hydromodpy.errors import DataError, HmpError
from hydromodpy.model.climate import (
    DAYS_PER_YEAR,
    basin_series,
    gauge_mm_per_day,
    on_each_day,
)
from hydromodpy.model.estimates import (
    GapRules,
    RechargeEstimatesOptions,
    estimate_recharge,
    gauge_infiltration_ratio,
)
from hydromodpy.model.soil import SoilProduct, mean_capacity_mm, soil_of
from hydromodpy.model.soil_budget import (
    budget_terms,
    law_water,
    ru_closing_budget,
    ru_ladder,
)
from hydromodpy.pipeline.data import DataStep, area_of, estimates_of
from hydromodpy.terrain.dem import Site
from hydromodpy.time import TimeAxis


def soil_report(soil: SoilProduct, loaded: dict[str, Loaded], area_km2: float | None) -> dict:
    """The soil budget of a soil run and what the outlet gauge says of it."""
    import pandas as pd

    report = {
        "start": str(np.datetime_as_string(soil.days[0], unit="D")),
        "end": str(np.datetime_as_string(soil.days[-1], unit="D")),
        "method": soil.options.method,
        "ru_mm": float(mean_capacity_mm(soil.options, soil.columns)),
        "spinup_cycles": soil.spinup_cycles,
        "never_full_columns": soil.never_full_columns,
        "mm_per_year": budget_terms(soil),
        "ru_ladder": ru_ladder(soil),
    }
    try:
        gauge = gauge_mm_per_day(loaded.get("discharge"), area_km2)
        gauge = gauge.reindex(pd.DatetimeIndex(soil.days))
        if not gauge.notna().any():
            raise DataError("the gauge has no value on the days of the run", code="E206")
    except DataError as error:
        return report | {"gauge": {"reason": str(error)}}
    report["gauge"] = {
        "station": loaded["discharge"].records[0].station_id,
        "mm_per_year": float(gauge.mean()) * DAYS_PER_YEAR,
        "days": int(gauge.notna().sum()),
        "catchment_area_km2": area_km2,
    }
    report["ru_closing"] = asdict(ru_closing_budget(soil, gauge.to_numpy()))
    gaps = GapRules(covered_share=soil.options.budget.gauged_share)
    try:
        ratio, yearly = gauge_infiltration_ratio(gauge.dropna(), gaps)
    except DataError as error:
        report["infiltration_ratio"] = {"reason": str(error)}
    else:
        report["infiltration_ratio"] = {
            "ratio": ratio,
            "years": len(yearly),
            "lowest": float(yearly.min()),
            "highest": float(yearly.max()),
        }
    return report


def estimates_report(
    options: RechargeEstimatesOptions,
    config,
    site: Site,
    step: DataStep,
    time: TimeAxis,
    soil: SoilProduct | None,
) -> dict:
    """The comparison of `[model.recharge_estimates]`: its rows and the methods that gave none."""
    import pandas as pd

    outline = site.polygons.get("watershed")

    def daily(water, days) -> tuple:
        index = pd.DatetimeIndex(days)
        return pd.Series(water[0], index), pd.Series(water[1], index)

    def loaded_water(loaded) -> tuple | None:
        recharge = on_each_day(basin_series(loaded.get("recharge"), outline))
        if recharge is None:
            return None
        runoff = on_each_day(basin_series(loaded.get("runoff"), outline))
        runoff = recharge * 0.0 if runoff is None else runoff.reindex(recharge.index).fillna(0.0)
        return recharge, runoff

    rain_minus_etr, compared, skipped = None, {}, {}
    if soil is None:
        try:
            run_water = loaded_water(step.loaded)
        except DataError as error:
            run_water, skipped["run"] = None, str(error)
    else:
        weights = soil.columns.basin_weight
        run_water = daily((soil.fluxes.recharge @ weights, soil.fluxes.runoff @ weights), soil.days)
        rain_minus_etr = pd.Series(
            (soil.precipitation - soil.fluxes.etr) @ weights, pd.DatetimeIndex(soil.days)
        )
    if options.laws():
        try:
            laws_soil = soil or soil_of(
                step.loaded, options.soil, time, site, config.model.weather_limits
            )
        except HmpError as error:
            skipped["soil_methods"] = str(error)  # a comparison never stops the run
        else:
            water, refused = law_water(laws_soil, options.laws())
            skipped |= refused
            compared = {law: daily(found, laws_soil.days) for law, found in water.items()}
    if step.compared is not None:
        record = config.data.recharge
        name = record.formula or "+".join(dict.fromkeys(s.source for s in record.sources))
        try:
            aside = loaded_water(step.compared)
        except DataError as error:
            skipped["compare_loaded"] = str(error)
        else:
            if aside is None:
                skipped["compare_loaded"] = "[data.recharge] loaded no series"
            else:
                compared[name] = aside
    run = config.run
    rows, more = estimate_recharge(
        options,
        step.loaded,
        area_km2=area_of(site),
        outline=outline,
        window=None if run.start is None else (run.start, run.end),
        run_water=run_water,
        rain_minus_etr=rain_minus_etr,
        compared=compared,
    )
    return {"rows": rows, "skipped": skipped | more}


def recharge_reports(
    config, site: Site, step: DataStep, time: TimeAxis, soil: SoilProduct | None
) -> dict[str, dict]:
    """The closure, the soil budget and the recharge estimates of a run, the ones it asks for.

    `soil` is the daily balance of the columns, which the Model keeps on its cells only.
    """
    reports = {}
    if step.closure is not None:
        closure = asdict(step.closure) | {"warning": step.closure.warning()}
        for bound in ("start", "end"):
            closure[bound] = None if closure[bound] is None else closure[bound].isoformat()
        reports["volume_closure"] = closure
    if soil is not None:
        reports["soil_budget"] = soil_report(soil, step.loaded, area_of(site))
    options = estimates_of(config)
    if options is not None:
        reports["recharge_estimates"] = estimates_report(options, config, site, step, time, soil)
    return reports
