"""The five steady Dupuit cases of the v2 run under MODFLOW 6 and meet their closed forms.

Each case is a v2 project file (tests/scenarios/projects/dupuit_*.toml), run end to end by
`run_file`. The tolerances are the v2 ones (validation_cases/analytical/steady/<case>/
tolerances*.toml).
"""

from __future__ import annotations

import shutil
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.pipeline.run import run_file

PROJECTS = Path(__file__).parent / "projects"
DAY = 86400.0


def watertable(folder: Path, shape: tuple[int, int]) -> np.ndarray:
    """The head of the last period, (rows, columns), row 0 north."""
    import zarr

    head = zarr.open_group(str(folder / "fields.zarr"), mode="r")["head"][-1, 0, :]
    return np.asarray(head, dtype=float).reshape(shape)


def run_case(name: str, scratch: Path):
    project = scratch / "project.toml"
    shutil.copy(PROJECTS / f"dupuit_{name}.toml", project)
    result = run_file(project)
    assert (result.folder / "outcome.json").read_text().count('"completed"') == 1
    return result


def rmse(a, b) -> float:
    return float(np.sqrt(np.mean((np.asarray(a) - np.asarray(b)) ** 2)))


# x of the column centres of the 400 m strip, and of the two boundary columns
X = 5.0 + 10.0 * np.arange(40)
WEST, EAST = 5.0, 395.0
K = 1e-4


def fixed_head(x):
    hw, he = 10.0, 5.0
    return np.sqrt(hw**2 + (he**2 - hw**2) * (x - WEST) / (EAST - WEST))


def uniform_recharge(x):
    hw = he = 5.0
    r, length, lx = 3.0e-3 / DAY, EAST - WEST, x - WEST
    return np.sqrt(hw**2 + (he**2 - hw**2) * (lx / length) + (r / K) * lx * (length - lx))


def divide_river(x):
    r, length, lx = 1.0e-3 / DAY, EAST, np.clip(x, 0.0, EAST)
    return np.sqrt(5.0**2 + (r / K) * (length**2 - lx**2))


@pytest.mark.parametrize(
    ("case", "reference", "rms_tol", "max_tol"),
    [
        ("fixed_head_1d", fixed_head, 0.011, 0.016),
        ("uniform_recharge_1d", uniform_recharge, 0.014, 0.016),
        ("divide_river_1d", divide_river, 0.012, 0.014),
    ],
)
def test_a_strip_meets_its_dupuit_profile(case, reference, rms_tol, max_tol, scratch):
    heads = watertable(run_case(case, scratch).folder, (5, 40))
    expected = reference(np.clip(X, WEST, EAST))
    profile = heads.mean(axis=0)
    assert rmse(profile, expected) < rms_tol
    assert np.max(np.abs(profile - expected)) < max_tol
    assert np.max(np.std(heads, axis=0)) < 1e-5


def test_the_seepage_face_starts_where_the_closed_form_puts_it(scratch):
    length, slope, k, r, dx = 400.0, 0.02, 2.5e-4, 8.64e-3 / DAY, 5.0
    folder = run_case("seepage_limit_1d", scratch).folder
    heads = watertable(folder, (5, 80))
    x_m = length - (2.5 + dx * np.arange(80))
    ground = 0.05 + 7.9 * np.linspace(1.0, 0.0, 80)
    assert np.max(np.abs(ground - slope * x_m)) < 1e-9
    seeping = np.flatnonzero((heads >= ground[None, :]).all(axis=0))
    numerical = x_m[seeping.min()] + dx / 2 if seeping.size else 0.0
    x_e = length / (1.0 + slope**2 * k / r)
    assert abs(numerical - x_e) < 10.0
    free = (slope * x_e) ** 2 + 2.0 * (r / k) * (length * (x_m - x_e) - 0.5 * (x_m**2 - x_e**2))
    analytical = np.where(x_m <= x_e, slope * x_m, np.sqrt(np.maximum(free, 0.0)))
    assert np.max(np.abs(heads[0] - analytical)) < 0.02


def test_the_island_lens_meets_its_radial_profile(scratch):
    k, r, z_b, a = 5e-6, 1.0e-3 / DAY, -5.0, 200.0
    heads = watertable(run_case("circular_island_ocean_2d", scratch).folder, (61, 61))
    centres = 10.0 * np.arange(61) + 5.0
    xx, yy = np.meshgrid(centres, centres[::-1])
    radius = np.hypot(xx - 305.0, yy - 305.0)
    dem = np.where(radius <= a, 12.0 * np.sqrt(np.maximum(0.0, 1.0 - (radius / a) ** 2)), -1.0)
    land = dem > 0.0
    edges = np.arange(0.0, 200.0, 10.0)
    numerical, reference, spread = [], [], []
    for i in range(edges.size - 1):
        last = i == edges.size - 2
        inside = (
            land
            & (radius >= edges[i])
            & ((radius <= edges[i + 1]) if last else (radius < edges[i + 1]))
        )
        if not inside.any():
            continue
        rr = radius[inside].mean()
        numerical.append(heads[inside].mean())
        reference.append(z_b + np.sqrt((0.0 - z_b) ** 2 + r / (2 * k) * (a**2 - rr**2)))
        spread.append(np.std(heads[inside]))
    assert rmse(numerical, reference) < 0.10
    assert np.max(np.abs(np.subtract(numerical, reference))) < 0.19
    assert max(spread) < 0.23
    assert np.min(dem[land] - heads[land]) > -0.39
