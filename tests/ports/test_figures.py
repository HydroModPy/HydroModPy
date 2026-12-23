"""Port of the figures: every entry of FIGURES meets the contract, by name.

Every figure of `FIGURES` is either played from one small run (`tests/small_project.py` with a
discharge record), one calibration session (`tests/unit/test_figures_calibration.py`) or one
campaign (`tests/unit/test_figures_sites.py`), or listed once in `NEEDS_MORE_THAN_SMALL_RUN`
with the reason. A new figure added to `FIGURES` without being played or listed fails here.
"""

from __future__ import annotations

import inspect
import logging
import os
import signal
import uuid
from importlib import metadata
from pathlib import Path
from types import MappingProxyType

import geopandas as gpd
import matplotlib
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import pytest
from matplotlib.figure import Figure
from pydantic import BaseModel
from shapely.geometry import box

from hydromodpy import figures, registry
from hydromodpy.errors import DisplayError
from hydromodpy.figures import FIGURES
from hydromodpy.figures.request import draw, options_class, options_of, subject_of
from hydromodpy.pipeline.run import run as play_run
from tests.small_project import small, write_record
from tests.unit.test_figures_calibration import make_session
from tests.unit.test_figures_sites import make_runs

SUBJECTS = ("run", "session", "sites")
INTERACTIVE = frozenset({"interactive_map", "interactive_series", "map_3d"})
"""Figures drawn with Plotly instead of Matplotlib."""

# Figures played from the small run, the calibration session or the campaign table, with the
# options each needs beyond its defaults. A callable value receives the subjects dict.
PLAYED: dict[str, dict[str, object] | object] = {
    "budget_error": {},
    "calibration_landscape": {"phase": "both"},
    "calibration_progress": {},
    "distribution": {"variable": "discharge"},
    "duration_curve": {},
    "ensemble_band": lambda subjects: {"runs": str(subjects["runs_dir"])},
    "fitted_series": {"phase": "both"},
    "flow_directions": {},
    "hydrograph": {},
    "id_card": {},
    "interactive_map": {},
    "interactive_series": {"variable": "discharge"},
    "map": {},
    "map_3d": {},
    "months": {},
    "network": {"show": "flowing"},
    "network_expansion": {},
    "observed_against_simulated": {},
    "parameter_costs": {"phase": "both"},
    "parameter_space": {"x": "model.K", "y": "model.Sy", "score": "nse"},
    "parameter_values": {"phase": "both"},
    "profile": {},
    "recession": {"max_recharge": None},
    "residuals": {},
    "root_search": {"phase": "conductivity"},
    "section": {},
    "series": {"variable": "discharge"},
    "sites_distribution": {"variable": "nse"},
    "sites_map": {"variable": "nse", "case": "high"},
    "water_budget": {},
}

# Figures whose input the small run does not hold, with what is missing.
NEEDS_MORE_THAN_SMALL_RUN: dict[str, str] = {
    "lake_abacus": "needs [model.lakes] so timeseries holds lake stages",
    "lake_budget": "needs [model.lakes] so timeseries and budgets hold a lake",
    "observed_network_heads": "needs a mapped hydrography (stream_network_observed table)",
    "particle_tracks": "needs a particle transport writing particle_tracks",
    "recharge_estimates": "needs [model.recharge_estimates] to write the estimates report",
    "recharge_signals": "needs [model.recharge_estimates] to write the estimates report",
    "residence_times": "needs a particle transport writing particle_tracks",
    "stream_profile": "needs routed streams ([model.streams] writing stream_reaches)",
    "travel_time": "needs a particle transport writing particle_tracks",
    "water_balance_loop": "needs [model.recharge_estimates] to write the estimates report",
}

NAMES = sorted(FIGURES)


def _process_state() -> dict[str, object]:
    """What rule 15 forbids a figure to alter in its process."""
    return {
        "cwd": str(Path.cwd()),
        "environ": dict(os.environ),
        "signals": {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)},
        "root_handlers": list(logging.root.handlers),
        "rcParams": dict(matplotlib.rcParams),
        "backend": matplotlib.get_backend(),
    }


def _options_for(name: str, subjects: dict[str, object]) -> dict[str, object]:
    raw = PLAYED[name]
    return raw(subjects) if callable(raw) else dict(raw)


def _invalid_option(name: str) -> dict[str, object]:
    fields = options_class(name).model_fields
    if "width" in fields:
        return {"width": "giant"}
    if "exaggeration" in fields:
        return {"exaggeration": -1.0}
    return {"scale": "bogus"}


@pytest.fixture(scope="module")
def subjects() -> dict[str, object]:
    """One small run with a discharge record, one calibration session and one campaign table."""
    root = Path(
        os.environ.get("HMP_TEST_SCRATCH_ROOT", Path.home() / ".cache" / "hmp-test-scratch")
    )
    folder = root / f"figures_{uuid.uuid4().hex[:10]}"
    run_folder = folder / "small"
    run_folder.mkdir(parents=True)
    dates = pd.date_range("2001-01-01", "2001-12-31", freq="MS")
    record = pd.Series(np.linspace(0.005, 0.015, len(dates)), index=dates)
    rec_set = write_record(run_folder, "discharge", "m3/s", {"G1": (500.0, 500.0, record)})
    small_run = play_run(small(run_folder, rec_set))

    session = make_session(folder / "session")

    runs_dir = make_runs(folder / "campaign")
    sites = gpd.GeoDataFrame(
        {
            "site": ["a", "a", "b", "c", "d"],
            "case": ["low", "high", "low", "high", "high"],
            "run": ["a", "b", "c", "e", "a"],
            "status": ["completed"] * 5,
            "model.K": [1e-4, 2e-4, 5e-5, 1e-4, 3e-4],
            "model.Sy": [0.05, 0.06, 0.05, 0.08, 0.09],
            "nse": [0.9, 0.8, 0.7, 0.65, 0.75],
            "catchment_area": [1e6, 2e6, 3e6, 4e6, 5e6],
        },
        geometry=[box(1000 * i, 0, 1000 * i + 500, 500) for i in range(5)],
        crs="EPSG:2154",
    )
    sites.attrs["runs"] = str(runs_dir)
    return {"run": small_run, "session": session, "sites": sites, "runs_dir": runs_dir}


def test_every_figure_is_played_or_justified():
    played = set(PLAYED)
    skipped = set(NEEDS_MORE_THAN_SMALL_RUN)
    assert not (played & skipped), f"listed in both tables: {sorted(played & skipped)}"
    missing = set(FIGURES) - (played | skipped)
    assert not missing, f"figures neither played nor justified: {sorted(missing)}"
    stale = (played | skipped) - set(FIGURES)
    assert not stale, f"entries no longer in FIGURES: {sorted(stale)}"
    assert all(isinstance(why, str) and why.strip() for why in NEEDS_MORE_THAN_SMALL_RUN.values())


@pytest.mark.parametrize("name", NAMES)
def test_a_figure_meets_the_contract(name):
    fn = FIGURES[name]
    assert callable(fn)
    assert subject_of(name) in SUBJECTS
    assert (inspect.getdoc(fn) or "").strip()
    cls = options_class(name)
    assert issubclass(cls, BaseModel)
    assert cls.model_config.get("extra") == "forbid"
    for field_name, info in cls.model_fields.items():
        assert info.description and info.description.strip(), f"{name}.{field_name}"
    cls.model_json_schema()


@pytest.mark.parametrize("name", NAMES)
def test_a_figure_refuses_unknown_option_bad_value_and_wrong_subject(name, subjects):
    with pytest.raises(DisplayError) as unknown:
        options_of(name, {"no_such_option_xyz": 1})
    assert unknown.value.code == "E700"

    with pytest.raises(DisplayError) as bad:
        options_of(name, _invalid_option(name))
    assert bad.value.code == "E700"

    wrong_kind = "session" if subject_of(name) == "run" else "run"
    with pytest.raises(DisplayError) as wrong:
        draw(name, subjects[wrong_kind])
    assert wrong.value.code == "E700"


@pytest.mark.parametrize("name", sorted(PLAYED))
def test_a_played_figure_draws_leaves_open_figures_alone_and_has_finite_table(name, subjects):
    import plotly.graph_objects as go

    kind = subject_of(name)
    subject = subjects[kind]
    opts = _options_for(name, subjects)

    sentinel = plt.figure()
    try:
        before_nums = set(plt.get_fignums())
        before_state = _process_state()
        fig = draw(name, subject, opts)
        after_nums = set(plt.get_fignums())
        after_state = _process_state()

        if name in INTERACTIVE:
            assert isinstance(fig, go.Figure)
        else:
            assert isinstance(fig, Figure)
        assert before_nums <= after_nums, f"{name} closed an existing figure"
        assert after_state == before_state

        table_fn = getattr(figures, f"{name}_table", None)
        if table_fn is not None:
            table = table_fn(subject, **opts)
            assert isinstance(table, pd.DataFrame) and len(table) > 0
            numeric = table.select_dtypes(include=[np.number])
            assert not numeric.empty
            values = numeric.to_numpy(dtype=float)
            assert not np.isinf(values).any(), f"{name}_table returned infinite numbers"
            assert np.isfinite(values).any(), f"{name}_table has no finite number"
    finally:
        for num in set(plt.get_fignums()) - {sentinel.number}:
            plt.close(num)
        plt.close(sentinel)


@pytest.mark.parametrize("name", sorted(NEEDS_MORE_THAN_SMALL_RUN))
def test_an_unplayed_figure_refuses_the_small_run(name, subjects):
    before_state = _process_state()
    with pytest.raises(DisplayError) as caught:
        draw(name, subjects["run"])
    assert caught.value.code == "E700"
    assert _process_state() == before_state


def test_an_external_figure_is_served_and_frozen(monkeypatch):
    ep = metadata.EntryPoint("outside_fig", "hydromodpy.figures.maps:map", "hydromodpy.figure")
    monkeypatch.setattr(registry, "entry_points", lambda group: [ep])
    served = registry.with_plugins("figure", FIGURES)
    assert isinstance(served, MappingProxyType)
    assert served["outside_fig"] is FIGURES["map"]
    with pytest.raises(TypeError):
        served["other"] = FIGURES["map"]
