"""Potential evapotranspiration from the daily air temperature, numpy only.

A formula takes the daily mean temperature (degC) of each column, its latitude (degrees)
and the days, and returns the ETP in mm/day, never negative.

- `oudin`: ETP = Re / (lambda rho) x (T + 5) / 100 where T + 5 > 0, else 0 (Oudin et al.
  2005). Re is the extraterrestrial radiation of FAO-56 (Allen et al. 1998, eq. 21 to 25).
- `hamon`: ETP = 29.8 D e_sat(T) / (T + 273.2), D the day length in hours and e_sat in kPa
  (Hamon 1963), with the day length of Forsythe et al. (1995), as ESPERE codes it.

The day of the year is read from the date, so a leap year does not shift the seasons.
The arguments broadcast as in the v2: (T, N) temperature, (N,) latitude, (T,) days.
"""

from __future__ import annotations

import numpy as np

from hydromodpy.model.soil import guard_forcing

LATENT_HEAT_MJ_PER_KG = 2.45  # lambda of FAO-56 at about 20 degC
WATER_DENSITY_KG_PER_M3 = 1000.0
SOLAR_CONSTANT_MJ_PER_M2_MIN = 0.0820  # Gsc of FAO-56


def day_of_year(days: np.ndarray) -> np.ndarray:
    """Day of the year of each date, 1 on January 1st, shape (T,)."""
    days = np.asarray(days, dtype="datetime64[D]")
    return (days - days.astype("datetime64[Y]").astype("datetime64[D]")).astype(np.int64) + 1


def extraterrestrial_radiation(latitude_deg: np.ndarray, days: np.ndarray) -> np.ndarray:
    """Daily extraterrestrial radiation Re, MJ m-2 day-1, shape (T, N) (FAO-56 eq. 21)."""
    j = day_of_year(days)[:, np.newaxis].astype(np.float64)
    phi = np.radians(np.asarray(latitude_deg, dtype=np.float64))[np.newaxis, :]
    inverse_distance = 1.0 + 0.033 * np.cos(2.0 * np.pi * j / 365.0)
    declination = 0.409 * np.sin(2.0 * np.pi * j / 365.0 - 1.39)
    sunset_angle = np.arccos(np.clip(-np.tan(phi) * np.tan(declination), -1.0, 1.0))
    return (
        24.0
        * 60.0
        / np.pi
        * SOLAR_CONSTANT_MJ_PER_M2_MIN
        * inverse_distance
        * (
            sunset_angle * np.sin(phi) * np.sin(declination)
            + np.cos(phi) * np.cos(declination) * np.sin(sunset_angle)
        )
    )


def day_length_forsythe(latitude_deg: np.ndarray, days: np.ndarray) -> np.ndarray:
    """Day length in hours, shape (T, N), by the CBM model of Forsythe et al. (1995)."""
    j = day_of_year(days)[:, np.newaxis].astype(np.float64)
    phi = np.radians(np.asarray(latitude_deg, dtype=np.float64))[np.newaxis, :]
    revolution = 0.2163108 + 2.0 * np.arctan(0.9671396 * np.tan(0.00860 * (j - 186.0)))
    declination = np.arcsin(0.39795 * np.cos(revolution))
    return 24.0 / np.pi * np.arccos(np.clip(-np.tan(phi) * np.tan(declination), -1.0, 1.0))


def oudin(temperature: np.ndarray, latitude_deg: np.ndarray, days: np.ndarray) -> np.ndarray:
    """Oudin et al. (2005), mm/day."""
    re = extraterrestrial_radiation(latitude_deg, days)
    metres = re / (LATENT_HEAT_MJ_PER_KG * WATER_DENSITY_KG_PER_M3) * (temperature + 5.0) / 100.0
    return np.where(temperature + 5.0 > 0.0, 1000.0 * metres, 0.0)


def hamon(temperature: np.ndarray, latitude_deg: np.ndarray, days: np.ndarray) -> np.ndarray:
    """Hamon (1963) as ESPERE codes it, mm/day."""
    day_length = day_length_forsythe(latitude_deg, days)
    e_sat_kpa = 0.611 * np.exp(17.3 * temperature / (temperature + 237.3))
    return np.maximum(29.8 * day_length * e_sat_kpa / (temperature + 273.2), 0.0)


def cell_latitudes(x: np.ndarray, y: np.ndarray, crs: str) -> np.ndarray:
    """Latitude, degrees, of every cell of the (y, x) grid, flat in (y, x) order."""
    from pyproj import Transformer

    xx, yy = np.meshgrid(x, y)
    to_wgs84 = Transformer.from_crs(crs, "EPSG:4326", always_xy=True)
    _, latitude = to_wgs84.transform(xx.ravel(), yy.ravel())
    return np.asarray(latitude, dtype=np.float64)


def etp_on_grid(
    temperature: np.ndarray, x: np.ndarray, y: np.ndarray, crs: str, days: np.ndarray, formula: str
) -> np.ndarray:
    """The daily ETP, mm/day, of a (T, ny, nx) temperature grid by `formula`, same shape."""
    n_days = len(days)
    values = np.asarray(temperature, dtype=np.float64).reshape(n_days, x.size * y.size)
    guard_forcing(values, "temperature", days)
    etp = ETP[formula](values, cell_latitudes(x, y, crs), np.asarray(days, dtype="datetime64[D]"))
    return etp.reshape(n_days, y.size, x.size)


ETP = {"oudin": oudin, "hamon": hamon}
"""The formulas `[data.etp] formula` can name."""
