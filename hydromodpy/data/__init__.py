"""Data sources, one function per source, gathered by kind of data."""

from . import (
    climate,
    crossings,
    dem,
    geology,
    hydrography,
    lakes,
    landcover,
    oceanic,
    rasters,
    recharge,
    stations,
)

SOURCES = (
    climate.SOURCES
    | recharge.SOURCES
    | stations.SOURCES
    | dem.SOURCES
    | geology.SOURCES
    | hydrography.SOURCES
    | crossings.SOURCES
    | lakes.SOURCES
    | landcover.SOURCES
    | oceanic.SOURCES
    | rasters.SOURCES
)
SECTIONS = (
    climate.SECTIONS
    | recharge.SECTIONS
    | stations.SECTIONS
    | dem.SECTIONS
    | geology.SECTIONS
    | hydrography.SECTIONS
    | crossings.SECTIONS
    | lakes.SECTIONS
    | landcover.SECTIONS
    | oceanic.SECTIONS
    | rasters.SECTIONS
)
