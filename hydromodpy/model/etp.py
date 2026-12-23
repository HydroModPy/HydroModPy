"""Daily potential evapotranspiration from air temperature, numpy only.

Two temperature-based formulas return daily potential evapotranspiration (mm/day,
never negative) from daily mean air temperature ``T`` (degC, shape ``(T, N)``),
latitude ``phi`` (degrees, shape ``(N,)``) and calendar dates ``days`` (shape
``(T,)``):

- ``oudin`` (Oudin et al. 2005):
  ``ETP = 1000 * Re / (lambda * rho) * (T + 5) / 100`` where ``T + 5 > 0``, else 0,
  with extraterrestrial radiation ``Re`` (MJ m-2 day-1) from FAO-56 (Allen et al.
  1998, eq. 21-25).
- ``hamon`` (Hamon 1963):
  ``ETP = 29.8 * D * e_sat(T) / (T + 273.2)``, with day length ``D`` (hours) from
  Forsythe et al. (1995) and saturation vapour pressure ``e_sat`` (kPa).

The day of the year is read from the calendar date so leap years do not shift the
seasonal cycle.
"""

from __future__ import annotations

import numpy as np

from hydromodpy.model.climate import WeatherLimits
from hydromodpy.model.soil import guard_forcing

LATENT_HEAT_MJ_PER_KG = 2.45  # FAO-56 lambda at ~20 degC
WATER_DENSITY_KG_PER_M3 = 1000.0
SOLAR_CONSTANT_MJ_PER_M2_MIN = 0.0820  # FAO-56 Gsc
MINUTES_PER_DAY = 24.0 * 60.0
HOURS_PER_DAY = 24.0
DAYS_PER_YEAR = 365.0
MM_PER_M = 1000.0


def day_of_year(days: np.ndarray) -> np.ndarray:
    """Calendar day of the year (1 on January 1st), int64 shape ``(T,)``.

    Parameters
    ----------
    days : np.ndarray
        Calendar dates, read at day precision.

    Returns
    -------
    np.ndarray
        Day of the year of each date, int64, 1 on January 1st.
    """
    days = np.asarray(days, dtype="datetime64[D]")
    return (days - days.astype("datetime64[Y]").astype("datetime64[D]")).astype(np.int64) + 1


def extraterrestrial_radiation(latitude_deg: np.ndarray, days: np.ndarray) -> np.ndarray:
    """Daily extraterrestrial radiation ``Re`` in MJ m-2 day-1, shape ``(T, N)`` (FAO-56 eq. 21).

    Parameters
    ----------
    latitude_deg : np.ndarray
        Latitude of each point, in degrees, (N,).
    days : np.ndarray
        Calendar dates, (T,).

    Returns
    -------
    np.ndarray
        Radiation at the top of the atmosphere in MJ m-2 day-1, (T, N).
    """
    j = day_of_year(days)[:, np.newaxis].astype(np.float64)
    phi = np.radians(np.asarray(latitude_deg, dtype=np.float64))[np.newaxis, :]
    inverse_distance = 1.0 + 0.033 * np.cos(2.0 * np.pi * j / DAYS_PER_YEAR)
    declination = 0.409 * np.sin(2.0 * np.pi * j / DAYS_PER_YEAR - 1.39)
    sunset_angle = np.arccos(np.clip(-np.tan(phi) * np.tan(declination), -1.0, 1.0))
    return (
        MINUTES_PER_DAY
        / np.pi
        * SOLAR_CONSTANT_MJ_PER_M2_MIN
        * inverse_distance
        * (
            sunset_angle * np.sin(phi) * np.sin(declination)
            + np.cos(phi) * np.cos(declination) * np.sin(sunset_angle)
        )
    )


def day_length_forsythe(latitude_deg: np.ndarray, days: np.ndarray) -> np.ndarray:
    """Photoperiod ``D`` in hours, shape ``(T, N)``, CBM model of Forsythe et al. (1995).

    Parameters
    ----------
    latitude_deg : np.ndarray
        Latitude of each point, in degrees, (N,).
    days : np.ndarray
        Calendar dates, (T,).

    Returns
    -------
    np.ndarray
        Day length in hours, (T, N).
    """
    j = day_of_year(days)[:, np.newaxis].astype(np.float64)
    phi = np.radians(np.asarray(latitude_deg, dtype=np.float64))[np.newaxis, :]
    revolution = 0.2163108 + 2.0 * np.arctan(0.9671396 * np.tan(0.00860 * (j - 186.0)))
    declination = np.arcsin(0.39795 * np.cos(revolution))
    return HOURS_PER_DAY / np.pi * np.arccos(np.clip(-np.tan(phi) * np.tan(declination), -1.0, 1.0))


def oudin(temperature: np.ndarray, latitude_deg: np.ndarray, days: np.ndarray) -> np.ndarray:
    """Daily ETP in mm/day by Oudin et al. (2005), zero when ``temperature <= -5`` degC.

    Parameters
    ----------
    temperature : np.ndarray
        Daily mean air temperature in degC, (T, N).
    latitude_deg : np.ndarray
        Latitude of each point, in degrees, (N,).
    days : np.ndarray
        Calendar dates, (T,).

    Returns
    -------
    np.ndarray
        Potential evapotranspiration in mm/day, (T, N).
    """
    re = extraterrestrial_radiation(latitude_deg, days)
    metres = re / (LATENT_HEAT_MJ_PER_KG * WATER_DENSITY_KG_PER_M3) * (temperature + 5.0) / 100.0
    return np.where(temperature + 5.0 > 0.0, MM_PER_M * metres, 0.0)


def hamon(temperature: np.ndarray, latitude_deg: np.ndarray, days: np.ndarray) -> np.ndarray:
    """Daily ETP in mm/day by Hamon (1963) with Forsythe day length, never negative.

    Parameters
    ----------
    temperature : np.ndarray
        Daily mean air temperature in degC, (T, N).
    latitude_deg : np.ndarray
        Latitude of each point, in degrees, (N,).
    days : np.ndarray
        Calendar dates, (T,).

    Returns
    -------
    np.ndarray
        Potential evapotranspiration in mm/day, (T, N).
    """
    day_length = day_length_forsythe(latitude_deg, days)
    e_sat_kpa = 0.611 * np.exp(17.3 * temperature / (temperature + 237.3))
    return np.maximum(29.8 * day_length * e_sat_kpa / (temperature + 273.2), 0.0)


def cell_latitudes(x: np.ndarray, y: np.ndarray, crs: str) -> np.ndarray:
    """WGS84 latitude in degrees of each cell of the ``(y, x)`` grid, flattened row-major.

    Parameters
    ----------
    x : np.ndarray
        Cell coordinates along x, in `crs`, (nx,). Set in `pipeline.data.computed_pet`.
    y : np.ndarray
        Cell coordinates along y, in `crs`, (ny,). Set in `pipeline.data.computed_pet`.
    crs : str
        CRS of `x` and `y`. Set in `pipeline.data._pet_grid`.

    Returns
    -------
    np.ndarray
        WGS84 latitude of each cell in degrees, (ny * nx,), row-major.
    """
    from pyproj import Transformer

    xx, yy = np.meshgrid(x, y)
    _, latitude = Transformer.from_crs(crs, "EPSG:4326", always_xy=True).transform(
        xx.ravel(), yy.ravel()
    )
    return np.asarray(latitude, dtype=np.float64)


def etp_on_grid(
    temperature: np.ndarray,
    x: np.ndarray,
    y: np.ndarray,
    crs: str,
    days: np.ndarray,
    formula: str,
    limits: WeatherLimits = WeatherLimits(),
) -> np.ndarray:
    """Daily ETP in mm/day on a ``(T, ny, nx)`` temperature grid using ``formula``.

    Parameters
    ----------
    temperature : np.ndarray
        Daily mean air temperature in degC, (T, ny, nx), from `model.climate.grids_of`.
    x : np.ndarray
        Pixel centres along x, in `crs`, (nx,). Set in `pipeline.data.computed_pet`.
    y : np.ndarray
        Pixel centres along y, in `crs`, (ny,). Set in `pipeline.data.computed_pet`.
    crs : str
        CRS of the temperature grid. Set in `pipeline.data._pet_grid`.
    days : np.ndarray
        Date of each temperature slice, (T,). Set in `pipeline.data.computed_pet`.
    formula : str
        Key of `ETP`, `oudin` or `hamon`, from `[data.pet]`.
    limits : WeatherLimits, optional
        Bounds past which a daily value is refused as being in another unit, from
        `[model.weather_limits]`.

    Returns
    -------
    np.ndarray
        Potential evapotranspiration in mm/day, (T, ny, nx).
    """
    n_days = len(days)
    values = np.asarray(temperature, dtype=np.float64).reshape(n_days, x.size * y.size)
    guard_forcing(values, "temperature", days, limits)
    etp = ETP[formula](values, cell_latitudes(x, y, crs), np.asarray(days, dtype="datetime64[D]"))
    return etp.reshape(n_days, y.size, x.size)


ETP = {"oudin": oudin, "hamon": hamon}
"""Temperature-based ETP formulas selectable under ``[data.pet] formula``."""
