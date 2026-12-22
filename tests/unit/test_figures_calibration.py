"""The figures of a calibration session, on a hand-made session folder.

The session holds the phases the figures read: "conductivity", a root search on one log parameter
with signed gaps, mean recharge and the two distances of the network; "both", a search on two
parameters with a posterior sample and series files, one trial of which holds no Sy; "pere", a
phase searched one site at a time; plus small phases for the refusals and the edge cases (a
skipped phase, a partial one, a null width, no width, zero and negative costs, two signed targets,
a non-conductivity root, undated series). Every expected number is worked out by hand from the
lines of `trials.jsonl` written below.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from matplotlib.colors import LogNorm
from matplotlib.dates import date2num

from hydromodpy.calibration import open_session
from hydromodpy.calibration.journal import Session
from hydromodpy.errors import DisplayError
from hydromodpy.figures import calibration as figures

ROOT_K = [1e-6, 1e-5, 1e-4, 3e-4, 1e-3]  # the K of the trials of the phase conductivity
ROOT_SIGNED = [100.0, 40.0, -20.0, -60.0, -90.0]  # cost is its absolute value
RECHARGE = 1e-8  # m/s, the mean recharge every trial of the phase conductivity reports

BOTH = [  # trial, K, Sy, cost of the phase both; trial 7 holds no Sy
    (1, 1e-6, 0.01, 9.0),
    (2, 3e-5, 0.08, 0.5),
    (3, 1e-4, 0.10, 1.5),
    (4, 5e-5, 0.05, 0.9),
    (5, 2e-4, 0.15, 4.0),
    (6, 8e-4, 0.18, 7.0),
    (7, 6e-4, None, 8.0),
]
OBSERVED = np.arange(1.0, 13.0)  # m3/s, one value per month of 2001
MONTHS = pd.date_range("2001-01-01", periods=12, freq="MS")

WIDE = [(1, 2e-6, 5.0), (2, 5e-5, 1.0), (3, 5e-4, 2.0)]  # trial, K, cost of the phase wide
NOWIDTH = [(1, 1e-6, 0.95), (2, 1e-5, 0.98), (3, 1e-4, 2.0), (4, 1e-3, 0.9)]  # phase nowidth
ZEROCOST = [(1, 1e-6, 0.01, 0.0), (2, 1e-5, 0.05, -1.0), (3, 1e-4, 0.10, 2.0)]  # phase zerocost
SYROOT = [(1, 0.02, 30.0), (2, 0.08, -10.0), (3, 0.15, -40.0)]  # trial, Sy, signed of syroot
TWOROOTS = [(1, 1e-6, 50.0), (2, 1e-4, -50.0)]  # trial, K, signed of tworoots
STOPPED = [(1, 0.05, 0.4), (2, 0.10, 0.2)]  # trial, Sy, cost of the phase stopped
PERE = [  # site, trial, K, cost of the phase pere
    ("gauge", 1, 1e-5, 3.0),
    ("gauge", 2, 1e-4, 1.0),
    ("pont", 3, 2e-5, 5.0),
    ("pont", 4, 2e-4, 2.0),
]


def _line(
    trial: int,
    phase: str,
    values: dict,
    cost: float | None,
    signed: float | None,
    parts: dict,
    site: str | None = None,
    series: str | None = None,
) -> dict:
    return {
        "trial": trial,
        "phase": phase,
        "site": site,
        "why": None,
        "values": values,
        "cost": cost,
        "signed": signed,
        "error": None,
        "known": False,
        "seconds": 1.0,
        "ended_at": "2026-12-21T00:00:00+00:00",
        "cases": {
            "gauge": {
                "key": "k",
                "values": values,
                "changes": None,
                "cost": cost,
                "signed": signed,
                "parts": parts,
                "log_likelihood": None,
                "series": series,
                "error": None,
            }
        },
    }


def _root_line(i: int) -> dict:
    signed = ROOT_SIGNED[i]
    parts = {
        "streams": abs(signed),
        "streams.mean_recharge": RECHARGE,
        "streams.D_so": 100.0 + 10 * i,
        "streams.D_os": 50.0 - 5 * i,
    }
    return _line(i + 1, "conductivity", {"K": ROOT_K[i]}, abs(signed), signed, parts)


def _phase(name: str, parameters: dict, targets: dict, best: dict | None, **extra) -> dict:
    row = {
        "name": name,
        "status": extra.pop("status", "completed"),
        "method": "grid",
        "options": {},
        "seed": 0,
        "parallel": 1,
        "max_trials": 10,
        "trials": 10,
        "failed": {},
        "parameters": parameters,
        "targets": targets,
        "fitted": [],
        "says": "",
        "laws": [],
        "best": best,
        "unrecorded": {},
    }
    row |= extra
    return row


def _best(trial: int, values: dict, cost: float, **extra) -> dict:
    return {
        "trial": trial,
        "cost": cost,
        "values": values,
        "parts": {},
        "at_bounds": [],
        "cases": {},
        "runs": {},
        **extra,
    }


def _width(low, high, kind: str = "interval") -> dict:
    return {"low": low, "high": high, "kind": kind, "on_bound": False, "sigma": 0.1, "says": ""}


def make_session(root: Path) -> Session:
    """A session folder with all the phases and the series of the good trials of "both"."""
    folder = root / "test_session"
    (folder / "series").mkdir(parents=True)
    (folder / "config.toml").write_text(
        '[run]\nname = "test"\n\n'
        "[calibration.targets.streams]\n"
        'observed = "data.hydrography"\nmetric = "distance_gap"\n\n'
        "[calibration.targets.discharge]\n"
        'observed = "data.discharge"\nmetric = "nse_log"\n'
        "period = [2001-01-01, 2001-06-30]\ncheck_period = [2002-01-01, 2002-12-31]\n",
        encoding="utf-8",
    )
    lines = [_root_line(i) for i in range(5)]
    for trial, k, sy, cost in BOTH:
        series = None
        if trial in (2, 3, 4):  # the kept trial and the good ones hold a series
            series = f"series/both-{trial}.parquet"
            pd.DataFrame(
                {
                    "target": "discharge",
                    "station": "GAUGE",
                    "time": MONTHS,
                    "observed": OBSERVED,
                    "simulated": OBSERVED + (trial - 2),
                }
            ).to_parquet(folder / series, index=False)
        lines.append(
            _line(trial, "both", {"K": k, "Sy": sy}, cost, None, {"discharge": cost}, series=series)
        )
    for trial, sy, cost in STOPPED:
        lines.append(_line(trial, "stopped", {"Sy": sy}, cost, None, {"discharge": cost}))
    for trial, k, cost in WIDE:
        lines.append(_line(trial, "wide", {"K": k}, cost, None, {"discharge": cost}))
    for trial, k, cost in NOWIDTH:
        lines.append(_line(trial, "nowidth", {"K": k}, cost, None, {"discharge": cost}))
    for trial, k, sy, cost in ZEROCOST:
        lines.append(_line(trial, "zerocost", {"K": k, "Sy": sy}, cost, None, {"discharge": cost}))
    for trial, k, signed in TWOROOTS:
        lines.append(
            _line(trial, "tworoots", {"K": k}, abs(signed), signed, {"streams": abs(signed)})
        )
    for trial, sy, signed in SYROOT:
        lines.append(
            _line(
                trial,
                "syroot",
                {"Sy": sy},
                abs(signed),
                signed,
                {"streams": abs(signed), "streams.mean_recharge": RECHARGE},
            )
        )
    for site, trial, k, cost in PERE:
        lines.append(_line(trial, "pere", {"K": k}, cost, None, {"discharge": cost}, site=site))
    # the phase nat holds one series of undated values
    pd.DataFrame(
        {
            "target": "discharge",
            "station": "GAUGE",
            "time": [pd.NaT],
            "observed": [1.0],
            "simulated": [1.0],
        }
    ).to_parquet(folder / "series" / "nat-1.parquet", index=False)
    lines.append(
        _line(1, "nat", {"K": 1e-4}, 1.0, None, {"discharge": 1.0}, series="series/nat-1.parquet")
    )
    (folder / "trials.jsonl").write_text(
        "\n".join(json.dumps(one) for one in lines) + "\n", encoding="utf-8"
    )
    k_log = {"low": 1e-6, "high": 1e-3, "scale": "log"}
    sy_lin = {"low": 0.01, "high": 0.2, "scale": "linear"}
    document = {
        "schema": "hydromodpy.session",
        "version": "1",
        "asked": "test",
        "status": "completed",
        "started_at": "2026-12-21T00:00:00+00:00",
        "ended_at": "2026-12-21T00:01:00+00:00",
        "host": "bb",
        "pid": 0,
        "error": None,
        "keys": {"K": "model.K", "Sy": "model.Sy"},
        "sites": ["gauge"],
        "runs": {},
        "best": _best(2, {"K": 3e-5, "Sy": 0.08}, 0.5),
        "phases": [
            _phase(
                "conductivity",
                {"K": k_log},
                {"streams": 1},
                _best(3, {"K": 1e-4}, 20.0),
                uncertainty={
                    "sentences": [],
                    "shifts": [],
                    "together": [],
                    "widths": {"K": _width(5e-5, 2e-4, "tolerance")},
                },
            ),
            _phase(
                "both",
                {"K": k_log, "Sy": sy_lin},
                {"discharge": 12},
                _best(2, {"K": 3e-5, "Sy": 0.08}, 0.5),
                uncertainty={
                    "sentences": [],
                    "shifts": [],
                    "together": [],
                    "widths": {"K": _width(1e-5, 1e-4), "Sy": _width(0.02, 0.12)},
                },
                sample=[
                    {"K": 3e-5 * 10 ** (0.1 * i), "Sy": 0.08 + 0.005 * i} for i in range(-10, 10)
                ],
            ),
            _phase(
                "stopped",
                {"Sy": sy_lin},
                {"discharge": 2},
                _best(2, {"Sy": 0.10}, 0.2),
                status="partial",
            ),
            _phase(
                "wide",
                {"K": k_log},
                {"discharge": 3},
                _best(2, {"K": 5e-5}, 1.0),
                uncertainty={"widths": {"K": _width(1e-5, None)}},
            ),
            _phase(
                "nowidth",
                {"K": k_log},
                {"discharge": 4},
                _best(4, {"K": 1e-3}, 0.9),
                uncertainty={"widths": {"K": _width(None, None, "none")}},
            ),
            _phase(
                "zerocost",
                {"K": k_log, "Sy": sy_lin},
                {"discharge": 3},
                _best(2, {"K": 1e-5, "Sy": 0.05}, -1.0),
            ),
            _phase(
                "tworoots", {"K": k_log}, {"streams": 1, "balance": 1}, _best(2, {"K": 1e-4}, 50.0)
            ),
            _phase("syroot", {"Sy": sy_lin}, {"streams": 1}, _best(2, {"Sy": 0.08}, 10.0)),
            _phase("nat", {"K": k_log}, {"discharge": 1}, _best(1, {"K": 1e-4}, 1.0)),
            {
                "name": "skipped",
                "status": "skipped",
                "says": "conductivity did not end by its own rule",
            },
            _phase(
                "pere",
                {"K": k_log},
                {"discharge": 4},
                None,
                sites={
                    "gauge": {"status": "completed", "best": _best(2, {"K": 1e-4}, 1.0)},
                    "pont": {"status": "completed", "best": _best(4, {"K": 2e-4}, 2.0)},
                },
            ),
        ],
    }
    (folder / "session.json").write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return open_session(folder)


@pytest.fixture(scope="module")
def session(tmp_path_factory) -> Session:
    return make_session(tmp_path_factory.mktemp("session"))


# -- the tables --------------------------------------------------------------------------------


def test_progress_table_runs_the_best_so_far_and_flags_the_kept(session):
    table = figures.calibration_progress_table(session)
    assert list(dict.fromkeys(table["phase"]))[:2] == ["conductivity", "both"]
    root = table[table["phase"] == "conductivity"]
    np.testing.assert_allclose(root["cost"], np.abs(ROOT_SIGNED))
    np.testing.assert_allclose(root["best"], [100.0, 40.0, 20.0, 20.0, 20.0])
    assert root["kept"].tolist() == [False, False, True, False, False]
    both = table[table["phase"] == "both"]
    np.testing.assert_allclose(both["best"], [9.0, 0.5, 0.5, 0.5, 0.5, 0.5, 0.5])
    assert both["kept"].tolist() == [False, True, False, False, False, False, False]
    stopped = table[
        table["phase"] == "stopped"
    ]  # a phase that did not end is drawn from its trials
    np.testing.assert_allclose(stopped["best"], [0.4, 0.2])


def test_landscape_table_flags_the_good_trials(session):
    table = figures.calibration_landscape_table(session, "both")
    assert list(table.columns) == ["K", "Sy", "trial", "cost", "kept", "good"]
    assert table["kept"].tolist() == [False, True, False, False, False, False, False]
    # good: K in [1e-5, 1e-4] and Sy in [0.02, 0.12]; the trial without Sy is not good
    assert table["good"].tolist() == [False, True, True, True, False, False, False]
    assert table.attrs["bounds"]["K"] == (1e-6, 1e-3, "log")


def test_root_search_table_reads_the_bracket_the_ratio_and_the_distances(session):
    table = figures.root_search_table(session, "conductivity")
    np.testing.assert_allclose(table["value"], ROOT_K)
    np.testing.assert_allclose(table["signed"], ROOT_SIGNED)
    np.testing.assert_allclose(table["ratio"], np.array(ROOT_K) / RECHARGE)
    np.testing.assert_allclose(table["d_so"], 100.0 + 10 * np.arange(5))
    np.testing.assert_allclose(table["d_os"], 50.0 - 5 * np.arange(5))
    assert table["kept"].tolist() == [False, False, True, False, False]
    assert table.attrs["parameter"] == "K"
    assert table.attrs["bounds"] == (1e-6, 1e-3, "log")
    assert table.attrs["conductivity"] is True
    assert table.attrs["gap_unit"] == "m"
    assert table.attrs["bracket"] == (1e-5, 1e-4)  # between the +40 and the -20
    ratio = np.array(ROOT_K) / RECHARGE
    assert table.attrs["bracket_ratio"] == (ratio[1], ratio[2])  # brought to the ratio


def test_root_search_table_of_a_non_conductivity_and_of_two_targets(session):
    sy = figures.root_search_table(session, "syroot")
    assert sy.attrs["conductivity"] is False  # Sy is no conductivity: the ratio is not drawn
    np.testing.assert_allclose(sy["value"], [row[1] for row in SYROOT])
    two = figures.root_search_table(session, "tworoots")
    assert two.attrs["gap_unit"] == ""  # two signed targets: the gap is divided by the accuracies


def test_parameter_costs_table(session):
    table = figures.parameter_costs_table(session, "both")
    assert table["good"].tolist() == [False, True, True, True, False, False, False]
    assert table.attrs["widths"]["Sy"]["low"] == 0.02


def test_parameter_values_table_reads_the_sample_then_the_good_trials(session):
    sampled = figures.parameter_values_table(session, "both")
    assert len(sampled) == 20 and list(sampled.columns) == ["K", "Sy"]
    np.testing.assert_allclose(sampled["K"], [3e-5 * 10 ** (0.1 * i) for i in range(-10, 10)])
    good = figures.parameter_values_table(session, "conductivity")
    assert good["trial"].tolist() == [3] and good["K"].iloc[0] == pytest.approx(1e-4)


def _phase_row(session: Session, name: str) -> dict:
    return next(row for row in session.document["phases"] if row["name"] == name)


def test_good_mask_without_width_falls_back_to_the_cost(session):
    table = figures.parameter_costs_table(session, "nowidth")
    # no width was found: the good trials are within 10 % of the best cost 0.9, so 0.99
    assert table["good"].tolist() == [True, True, False, True]  # 0.95 and 0.98, not 2.0
    assert figures.good_label(figures.widths_of(_phase_row(session, "nowidth"))) == (
        "within 10% of the best cost"
    )
    assert (
        figures.good_label(figures.widths_of(_phase_row(session, "both"))) == "inside the intervals"
    )


def test_good_mask_takes_a_null_end_as_open(session):
    table = figures.parameter_costs_table(session, "wide")  # the width of K has no high end
    assert table["good"].tolist() == [False, True, True]  # only the low end 1e-5 constrains


def test_fitted_series_table_bands_the_good_trials(session):
    table = figures.fitted_series_table(session, phase="both")
    assert list(table.columns) == [
        "target",
        "station",
        "variable",
        "start",
        "end",
        "observed",
        "kept",
        "low",
        "high",
    ]
    assert table["variable"].unique().tolist() == ["discharge"]
    np.testing.assert_allclose(table["observed"], OBSERVED)
    np.testing.assert_allclose(table["kept"], OBSERVED)  # trial 2, simulated = observed
    np.testing.assert_allclose(table["low"], OBSERVED)  # the best of the good trials 2, 3, 4
    np.testing.assert_allclose(table["high"], OBSERVED + 2.0)  # trial 4
    assert table["start"].iloc[1] == table["end"].iloc[0]  # a step runs to the stamp before its own
    period, check = table.attrs["periods"]["discharge"]
    assert [str(d) for d in period] == ["2001-01-01", "2001-06-30"]
    assert [str(d) for d in check] == ["2002-01-01", "2002-12-31"]


# -- the phases and their refusals -------------------------------------------------------------


def test_the_last_phase_is_the_default_and_the_skipped_one_is_refused(session):
    assert figures.phases_of(session)[-1]["name"] == "pere"  # the last phase, even one per site
    with pytest.raises(DisplayError, match="one site at a time.*gauge, pont"):
        figures.parameter_costs(session)  # the last phase is per site: it asks for site=
    with pytest.raises(DisplayError, match="no phase 'nope'.*its phases are"):
        figures.parameter_costs(session, phase="nope")
    with pytest.raises(DisplayError, match="skipped.*phases that ran are"):
        figures.parameter_costs(session, phase="skipped")
    bare = Session(session.path, {k: v for k, v in session.document.items() if k != "phases"})
    with pytest.raises(DisplayError, match="no phase yet"):
        figures.parameter_costs(bare)


def test_a_phase_searched_per_site_asks_for_its_site(session):
    table = figures.parameter_costs_table(session, "pere", site="gauge")
    assert table["trial"].tolist() == [1, 2]  # only the trials of the gauge
    with pytest.raises(DisplayError, match="has no site 'nope'.*gauge, pont"):
        figures.parameter_costs(session, phase="pere", site="nope")


# -- the figures -------------------------------------------------------------------------------


def test_progress_draws_one_panel_per_phase_and_names_the_status(session):
    fig = figures.calibration_progress(session)
    titles = [ax.get_title(loc="left") for ax in fig.axes]
    assert any("stopped (partial)" in title for title in titles)  # a phase not finished says so
    assert any("conductivity" in title for title in titles)
    ax = next(ax for ax in fig.axes if "both" in ax.get_title(loc="left"))
    assert "K = 3e-05 [1e-05, 0.0001]" in ax.get_title(
        loc="right"
    )  # the values found, in the title
    assert all(not ax.texts for ax in fig.axes)  # nothing over the points
    assert any("test_session" in t.get_text() for t in fig.texts)  # the footer


def test_landscape_draws_the_one_plane_of_two_parameters(session):
    fig = figures.calibration_landscape(session, phase="both")
    assert len(fig.axes) == 2  # the plane and its colour bar
    ax = fig.axes[0]
    assert ax.get_xscale() == "log" and ax.get_yscale() == "linear"
    assert ax.get_xlim() == (1e-6, 1e-3)  # the bounds of the search are the limits
    assert ax.get_xlabel() == "K (m s$^{-1}$)" and ax.get_ylabel() == "Sy"  # units from the options
    assert "both" in ax.get_title(loc="left")
    labels = [t.get_text() for t in ax.get_legend().get_texts()]
    assert "inside the intervals" in labels
    assert fig.axes[1].get_ylabel() == "Cost"


def test_landscape_uses_linear_colours_when_a_cost_is_zero_or_negative(session):
    fig = figures.calibration_landscape(session, phase="zerocost")
    scatter = next(c for c in fig.axes[0].collections if len(c.get_offsets()))
    assert not isinstance(scatter.norm, LogNorm)  # zero and negative costs: linear colours


def test_landscape_refuses_a_phase_of_one_parameter(session):
    with pytest.raises(DisplayError, match="one parameter"):
        figures.calibration_landscape(session, phase="conductivity")


def test_root_search_draws_the_ratio_on_a_log_axis_with_the_bracket_in_it(session):
    fig = figures.root_search(session, phase="conductivity")
    assert len(fig.axes) == 2  # the gap and the two distances
    ax = fig.axes[0]
    assert ax.get_xscale() == "log"  # K is searched in log, the ratio too
    line = next(line for line in ax.lines if line.get_label() == "signed gap")
    np.testing.assert_allclose(line.get_xdata(), np.array(ROOT_K) / RECHARGE)
    assert ax.get_xlabel() == "K / mean recharge"
    assert ax.get_ylabel() == "Signed gap (m)"  # one target in metres gives the gap its unit
    span = next(patch for patch in ax.patches if patch.get_label() == "closing bracket")
    x0, x1 = ax.get_xlim()
    assert (
        x0 <= span.get_x() and span.get_x() + span.get_width() <= x1
    )  # the bracket is in the drawn x
    second = fig.axes[1]
    assert [line.get_label() for line in second.lines] == [
        "simulated to observed",
        "observed to simulated",
    ]


def test_root_search_against_the_value_and_on_a_non_conductivity(session):
    fig = figures.root_search(session, phase="conductivity", against="value")
    ax = fig.axes[0]
    line = next(line for line in ax.lines if line.get_label() == "signed gap")
    np.testing.assert_allclose(line.get_xdata(), ROOT_K)
    assert ax.get_xscale() == "log" and ax.get_xlim() == (1e-6, 1e-3)
    assert ax.get_xlabel() == "K (m s$^{-1}$)"
    # Sy is no conductivity: the ratio is not drawn, the parameter itself is
    fig = figures.root_search(session, phase="syroot", against="ratio")
    ax = fig.axes[0]
    line = next(line for line in ax.lines if line.get_label() == "signed gap")
    np.testing.assert_allclose(line.get_xdata(), [row[1] for row in SYROOT])
    assert ax.get_xscale() == "linear" and ax.get_xlabel() == "Sy"


def test_root_search_takes_the_last_phase_that_searched_a_root(session):
    named = figures.root_search_table(session).attrs["title"]
    signed = session.trials().dropna(subset=["signed"])
    assert named == signed["phase"].iloc[-1] != figures.phases_of(session)[-1]["name"]


def test_root_search_gap_has_no_unit_with_two_signed_targets(session):
    fig = figures.root_search(session, phase="tworoots")
    assert fig.axes[0].get_ylabel() == "Signed gap"


def test_root_search_refuses_a_phase_without_signed_gaps(session):
    with pytest.raises(DisplayError, match="no trial of the phase both holds a signed gap"):
        figures.root_search(session, phase="both")


def test_parameter_costs_counts_the_missing_values_in_the_title(session):
    fig = figures.parameter_costs(session, phase="both")
    assert len(fig.axes) == 2
    assert fig.axes[0].get_xlabel() == "K (m s$^{-1}$)" and fig.axes[0].get_xscale() == "log"
    assert fig.axes[1].get_xlabel() == "Sy"
    assert fig.axes[1].get_title(loc="right") == "1 of 7 trials hold no Sy"  # left out and counted
    assert any(patch.get_label() == "interval found" for patch in fig.axes[1].patches)
    # a null end of a width is drawn up to the bound of the search
    fig = figures.parameter_costs(session, phase="wide")
    span = next(patch for patch in fig.axes[0].patches if patch.get_label() == "interval found")
    assert span.get_x() == pytest.approx(1e-5) and span.get_x() + span.get_width() == pytest.approx(
        1e-3
    )


def test_parameter_values_draws_the_sample_on_the_bins_of_the_whole_range(session):
    fig = figures.parameter_values(session, phase="both")
    assert len(fig.axes) == 2
    assert fig.axes[0].get_xscale() == "log" and fig.axes[0].get_xlim() == (1e-6, 1e-3)
    legend = [t.get_text() for t in fig.axes[0].get_legend().get_texts()]
    assert legend == ["every trial", "sample"]  # no line and no legend for the bounds
    # the sample of 20 draws a histogram of 12 bins over the whole range, the 7 trials draw ticks
    assert len(fig.axes[0].patches) == 12
    first, last = fig.axes[0].patches[0], fig.axes[0].patches[-1]
    assert first.get_x() == pytest.approx(1e-6)
    assert last.get_x() + last.get_width() == pytest.approx(1e-3)
    assert any(line.get_marker() == "|" for line in fig.axes[0].lines)  # the every-trial ticks


def test_parameter_values_draws_a_tick_per_trial_below_ten_good_ones(session):
    fig = figures.parameter_values(session, phase="conductivity")  # one good trial, no sample
    ax = fig.axes[0]
    assert not ax.patches  # no histogram
    ticks = [line for line in ax.lines if line.get_marker() == "|"]
    assert len(ticks) == 2 and len(ticks[1].get_xdata()) == 1  # every trial, then the one good one
    legend = [t.get_text() for t in ax.get_legend().get_texts()]
    assert legend == ["every trial", "inside the intervals"]
    with pytest.raises(DisplayError, match="bins takes one bin at least"):
        figures.parameter_values(session, phase="both", bins=0)


def test_parameter_values_legend_says_when_no_width_was_found(session):
    fig = figures.parameter_values(session, phase="nowidth")
    legend = [t.get_text() for t in fig.axes[0].get_legend().get_texts()]
    assert legend == ["every trial", "within 10% of the best cost"]


def test_fitted_series_draws_steps_the_periods_and_refuses_the_rest(session):
    fig = figures.fitted_series(session, phase="both")
    assert len(fig.axes) == 1
    ax = fig.axes[0]
    assert ax.get_ylabel() == "Stream discharge (m$^3$ s$^{-1}$)"
    assert "both" in ax.get_title(loc="left") and ax.get_title(loc="right") == "GAUGE"
    kept = next(patch for patch in ax.patches if patch.get_label() == "kept trial")
    assert type(kept).__name__ == "StepPatch"  # a step over the period of each value
    ys = kept.get_path().vertices[:, 1]
    np.testing.assert_allclose(np.unique(ys), OBSERVED)  # each value held over its period
    assert any(c.get_label() == "inside the intervals" for c in ax.collections)  # the band
    measured = next(line for line in ax.lines if line.get_label() == "measured")
    np.testing.assert_allclose(measured.get_ydata(), OBSERVED)
    spans = [p for p in ax.patches if p.get_label() in ("calibration period", "check period")]
    assert len(spans) == 1  # the check period holds no value of the series: it is not shaded
    assert spans[0].get_label() == "calibration period"
    x0 = date2num(pd.Timestamp("2001-01-01"))
    x1 = date2num(pd.Timestamp("2001-07-01"))  # the shading stops at the last day of the period
    assert spans[0].get_x() == pytest.approx(x0)
    assert spans[0].get_x() + spans[0].get_width() == pytest.approx(x1)
    with pytest.raises(DisplayError, match="scores only streams.*no series of the model"):
        figures.fitted_series(session, phase="conductivity")
    with pytest.raises(DisplayError, match="undated"):
        figures.fitted_series(session, phase="nat")
    with pytest.raises(DisplayError, match="one site at a time"):
        figures.fitted_series(session, phase="pere")


def test_the_footer_names_the_session_its_state_and_the_version(session):
    fig = figures.calibration_progress(session)
    text = next(t.get_text() for t in fig.texts if "HydroModPy" in t.get_text())
    assert text.startswith("test_session · HydroModPy ") and text.endswith("· completed")


def test_fitted_series_is_drawn_in_the_unit_of_its_label(tmp_path):
    make_session(tmp_path)
    folder = tmp_path / "test_session"
    config = folder / "config.toml"
    config.write_text(
        config.read_text().replace('metric = "nse_log"', 'variable = "concentration"')
    )
    ax = figures.fitted_series(open_session(folder), phase="both").axes[0]
    assert "mg L" in ax.get_ylabel()
    measured = next(line for line in ax.lines if line.get_label() == "measured")
    np.testing.assert_allclose(measured.get_ydata(), 1000.0 * OBSERVED)  # kg/m3 to mg/L
