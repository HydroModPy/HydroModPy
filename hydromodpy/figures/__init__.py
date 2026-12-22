"""The figures of a run, of a calibration and of a campaign, one function per figure.

    import hydromodpy as hmp
    fig = hmp.figures.hydrograph(run, scale="log")     # a matplotlib Figure
    fig.savefig("hydrograph.png")
    hmp.figures.hydrograph_table(run)                  # the numbers it draws, a DataFrame

A project draws the same functions at the end of a run, with the same words:

    [figures.draw.depth_in_october]
    figure = "map"
    variable = "water_table_depth"
    time = "2002-10-15"

To add a figure, write its function in the file of its family and add its line to the `FIGURES` of this
file. A figure of your own project stays a function of your script: it takes `run` and reads what it wants.
"""

from hydromodpy.registry import with_plugins

from . import (
    budget,
    calibration,
    comparison,
    interactive,
    lakes,
    maps,
    networks,
    particles,
    profiles,
    recessions,
    recharge,
    sections,
    site,
    sites,
    timeseries,
)
from .animations import animation
from .backdrop import Backdrop, backdrop_of
from .budget import budget_error, budget_error_table, water_budget, water_budget_table
from .calibration import (
    calibration_landscape,
    calibration_landscape_table,
    calibration_progress,
    calibration_progress_table,
    fitted_series,
    fitted_series_table,
    parameter_costs,
    parameter_costs_table,
    parameter_values,
    parameter_values_table,
    root_search,
    root_search_table,
)
from .comparison import distribution, duration_curve, months, observed_against_simulated, residuals
from .interactive import interactive_map, interactive_series, map_3d
from .lakes import lake_abacus, lake_abacus_table, lake_budget, lake_budget_table
from .maps import cells, map
from .networks import flow_directions, network, observed_network_heads
from .particles import (
    particle_tracks,
    residence_times,
    residence_times_table,
    travel_time,
    travel_time_table,
)
from .profiles import profile
from .recessions import recession, recession_table
from .recharge import (
    recharge_estimates,
    recharge_estimates_table,
    recharge_signals,
    recharge_signals_table,
    water_balance_loop,
    water_balance_loop_table,
)
from .sections import section, section_table, stream_profile, stream_profile_table
from .site import climate_summary, id_card, records, site_card, site_map, stations
from .sites import (
    ensemble_band,
    ensemble_band_table,
    parameter_space,
    parameter_space_table,
    sites_distribution,
    sites_distribution_table,
    sites_map,
    sites_map_table,
)
from .timeseries import (
    hydrograph,
    hydrograph_table,
    network_expansion,
    network_expansion_table,
    series,
    series_table,
)

FIGURES = with_plugins(
    group="figure",
    builtin=(
        budget.FIGURES
        | calibration.FIGURES
        | comparison.FIGURES
        | interactive.FIGURES
        | lakes.FIGURES
        | maps.FIGURES
        | networks.FIGURES
        | particles.FIGURES
        | profiles.FIGURES
        | recessions.FIGURES
        | recharge.FIGURES
        | sections.FIGURES
        | site.FIGURES
        | sites.FIGURES
        | timeseries.FIGURES
    ),
)
"""The figures by name, built-in and from the entry points of `hydromodpy.figure`."""

__all__ = [
    "FIGURES",
    "Backdrop",
    "animation",
    "backdrop_of",
    "budget_error",
    "budget_error_table",
    "calibration_landscape",
    "calibration_landscape_table",
    "calibration_progress",
    "calibration_progress_table",
    "cells",
    "climate_summary",
    "distribution",
    "duration_curve",
    "ensemble_band",
    "ensemble_band_table",
    "network_expansion_table",
    "fitted_series",
    "fitted_series_table",
    "flow_directions",
    "hydrograph",
    "hydrograph_table",
    "id_card",
    "interactive_map",
    "interactive_series",
    "lake_abacus",
    "lake_abacus_table",
    "lake_budget",
    "lake_budget_table",
    "map",
    "map_3d",
    "months",
    "network",
    "network_expansion",
    "observed_against_simulated",
    "observed_network_heads",
    "parameter_costs",
    "parameter_costs_table",
    "parameter_space",
    "parameter_space_table",
    "parameter_values",
    "parameter_values_table",
    "particle_tracks",
    "profile",
    "recession",
    "recession_table",
    "recharge_estimates",
    "recharge_estimates_table",
    "recharge_signals",
    "recharge_signals_table",
    "records",
    "residence_times",
    "residence_times_table",
    "residuals",
    "root_search",
    "root_search_table",
    "section",
    "section_table",
    "series",
    "series_table",
    "site_card",
    "site_map",
    "sites_distribution",
    "sites_distribution_table",
    "sites_map",
    "sites_map_table",
    "stations",
    "stream_profile",
    "stream_profile_table",
    "travel_time",
    "travel_time_table",
    "water_balance_loop",
    "water_balance_loop_table",
    "water_budget",
    "water_budget_table",
]
