"""The water budget and the closure error of a run, on a hand-made run.

The run is `tests.unit.run_folders.make_run` completed with a `descent_basin` on cells 0-11, which
differs from its `catchment_fraction` (1 on cells 0-9, 0.5 on 10-14, 0 beyond): the catchment of
the zone is the cells the table `budgets` sums, so it is 1200 m2 here, not the 1250 m2 of the
fractions, and the domain is the 16 active cells, 1600 m2, not the 20 cells. The `budgets` table is
written over the 12 months of 2002 in the two zones, without the rows of month 5 (a period the solver
did not save), with a lake term that enters and leaves in the same period, and a `mass_balance`
table for water and the solute NO3. Every expected number is worked out by hand: the mean of a term
weights each saved month by its length in seconds.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from hydromodpy.errors import DisplayError
from hydromodpy.figures import budget, theme
from hydromodpy.figures.quantities import MM_PER_DAY
from hydromodpy.figures.zones import zone_cells
from hydromodpy.runs.run import Run
from hydromodpy.runs.zarr_store import FolderStore
from tests.unit.run_folders import N_CELLS, N_LAYERS, make_run, time_of

BASIN = np.zeros(N_CELLS, dtype=bool)
BASIN[:12] = True  # the cells the table budgets sums as catchment, unlike catchment_fraction
CATCHMENT_AREA = 100.0 * int(BASIN.sum())  # m2
DOMAIN_AREA = 100.0 * 16  # the active cells 0 to 15
GAP = 5  # the month of 2002 the solver did not save
RECHARGE = 1.0e-4 * (1.0 + np.arange(12))  # m3/s, enters the aquifer
DRAIN = 5.0e-5 * np.ones(12)  # m3/s, leaves it
DRAIN_MOVER = 1.0e-5 * np.ones(12)  # m3/s, leaves it, same colour name as the drain
ELASTIC = 1.0e-6 * (1.0 + np.arange(12))  # m3/s, released from the elastic storage
YIELD = 2.0e-6 * np.ones(12)  # m3/s, taken by the yield storage
LAKE_IN = 2.0e-5 * (1.0 + np.arange(12))  # m3/s, enters the aquifer from the lake
LAKE_OUT = 1.0e-5 * np.ones(12)  # m3/s, leaves it in the same period
WATER_ERROR = 1.0e-3 * (1.0 + np.arange(12))  # %
SOLUTE_ERROR = 2.0e-3 * np.ones(12)  # %


def store_of(run: Run, n: int) -> FolderStore:
    return FolderStore(
        run.path, run.run_id, n_cells=N_CELLS, n_layers=N_LAYERS, precision="exact", n_time=n
    )


def write_basin(run: Run) -> None:
    """`descent_basin` on cells 0-11, so the zone catchment is not the `catchment_fraction`."""
    store_of(run, len(time_of()[0])).write_array(
        "descent_basin",
        BASIN,
        ("face",),
        {"basin_rule": "near_point", "long_name": "Basin of the outlet", "units": "1"},
    )


def write_budgets(run: Run, zones: tuple[str, ...]) -> None:
    """A `budgets` table over the 12 months without the rows of month `GAP`, each zone scaled."""
    ends, _, _ = time_of()
    n = len(ends)
    (run.path / "tables" / "budgets.parquet").unlink()
    frames = []
    for rank, zone in enumerate(zones):
        scale = float(rank + 1)
        frames += [
            pd.DataFrame(
                {
                    "timestep": np.arange(n),
                    "zone_id": zone,
                    "term": term,
                    "flux_in": flux_in * scale,
                    "flux_out": flux_out * scale,
                    "unit": "m3 s-1",
                }
            )
            for term, flux_in, flux_out in (
                ("budget_recharge", RECHARGE, np.zeros(n)),
                ("budget_drain", np.zeros(n), DRAIN),
                ("budget_drain_to_mover", np.zeros(n), DRAIN_MOVER),
                ("budget_storage_elastic", ELASTIC, np.zeros(n)),
                ("budget_storage_yield", np.zeros(n), YIELD),
                ("budget_lake", LAKE_IN, LAKE_OUT),
                ("budget_constant_head", np.zeros(n), np.zeros(n)),  # stays at zero
            )
        ]
    # no row at all at the gap month: the solver saved no term there
    table = pd.concat(frames, ignore_index=True)
    table = table[table["timestep"] != GAP]
    store_of(run, n).write_table("budgets", table)


def write_mass_balance(run: Run) -> None:
    ends, _, _ = time_of()
    n = len(ends)
    store_of(run, n).write_table(
        "mass_balance",
        pd.DataFrame(
            {
                "timestep": list(np.arange(n)) * 2,
                "quantity": ["water"] * n + ["NO3"] * n,
                "total_in": np.ones(2 * n),
                "total_out": np.ones(2 * n),
                "storage_in": np.zeros(2 * n),
                "storage_out": np.zeros(2 * n),
                "percent_error": np.concatenate([WATER_ERROR, SOLUTE_ERROR]),
                "unit": ["m3 s-1"] * n + ["kg s-1"] * n,
            }
        ),
    )


@pytest.fixture(scope="module")
def run(tmp_path_factory) -> Run:
    root = tmp_path_factory.mktemp("budget")
    found = make_run(root)
    write_basin(found)
    write_budgets(found, ("catchment", "domain"))
    write_mass_balance(found)
    return found


def mean_of(values: np.ndarray) -> float:
    """The mean of a per-period series over the saved months, each weighted by its length."""
    _, bounds, _ = time_of()
    lengths = (bounds[:, 1] - bounds[:, 0]).astype(float)
    held = np.isfinite(values)
    return float(np.sum(values[held] * lengths[held]) / np.sum(lengths[held]))


def gapped(values: np.ndarray) -> np.ndarray:
    """A per-period series with NaN at the month the solver did not save."""
    out = np.asarray(values, dtype=float).copy()
    out[GAP] = np.nan
    return out


def one_term(table: pd.DataFrame, term: str) -> pd.DataFrame:
    return table[table["term"] == term].sort_values("start").reset_index(drop=True)


def test_water_budget_table_holds_both_sides_the_net_and_the_mean(run):
    table = budget.water_budget_table(run)
    assert list(table.columns) == [
        "start",
        "end",
        "term",
        "flux_in",
        "flux_out",
        "flux",
        "mean_in",
        "mean_out",
    ]
    assert table.attrs["zone"] == "catchment"
    # the zero constant-head term is left out, the storage is one term
    assert set(table["term"]) == {
        "budget_recharge",
        "budget_drain",
        "budget_drain_to_mover",
        "budget_storage",
        "budget_lake",
        "across_the_divide",
    }
    recharge = one_term(table, "budget_recharge")
    np.testing.assert_allclose(recharge["flux_in"], gapped(RECHARGE))
    np.testing.assert_allclose(recharge["flux_out"], gapped(np.zeros(12)))
    np.testing.assert_allclose(recharge["flux"], gapped(RECHARGE))
    np.testing.assert_allclose(recharge["mean_in"], mean_of(gapped(RECHARGE)))
    # the lake enters and leaves in the same period: both sides and the net
    lake = one_term(table, "budget_lake")
    np.testing.assert_allclose(lake["flux_in"], gapped(LAKE_IN))
    np.testing.assert_allclose(lake["flux_out"], gapped(LAKE_OUT))
    np.testing.assert_allclose(lake["flux"], gapped(LAKE_IN - LAKE_OUT))
    storage = one_term(table, "budget_storage")
    np.testing.assert_allclose(storage["flux_in"], gapped(ELASTIC))
    np.testing.assert_allclose(storage["flux_out"], gapped(YIELD))
    np.testing.assert_allclose(storage["flux"], gapped(ELASTIC - YIELD))


def test_a_period_without_a_row_is_a_gap_and_not_in_the_mean(run):
    table = budget.water_budget_table(run)
    recharge = one_term(table, "budget_recharge")
    assert np.isnan(recharge["flux"][GAP])  # the gap is drawn as a gap, not a zero
    assert not np.isnan(recharge["flux"][GAP - 1])
    # the mean counts the 11 saved months only, not the gap as a zero
    np.testing.assert_allclose(recharge["mean_in"].iloc[0], mean_of(gapped(RECHARGE)))
    assert recharge["mean_in"].iloc[0] != pytest.approx(mean_of(RECHARGE))


def test_the_catchment_closes_by_difference_over_the_divide(run):
    table = budget.water_budget_table(run)
    divide = one_term(table, "across_the_divide")
    net = (
        gapped(RECHARGE)
        - gapped(DRAIN)
        - gapped(DRAIN_MOVER)
        + gapped(LAKE_IN - LAKE_OUT)
        + gapped(ELASTIC - YIELD)
    )
    np.testing.assert_allclose(divide["flux"], -net)  # found by difference, NaN at the gap too
    assert budget.label_of("across_the_divide") == "Across the divide"
    # over the domain there is no such term: the sum is the closure error
    domain = budget.water_budget_table(run, zone="domain")
    assert "across_the_divide" not in set(domain["term"])
    domain_recharge = one_term(domain, "budget_recharge")
    np.testing.assert_allclose(domain_recharge["flux"], 2.0 * gapped(RECHARGE))


def test_the_areas_come_from_the_zone_cells_not_the_fractions(run):
    # the catchment is the 12 cells of descent_basin (1200 m2), not sum(area * fraction) = 1250
    table = budget.water_budget_table(run)
    fig = budget.water_budget(run)
    bars = fig.axes[1].patches
    recharge = one_term(table, "budget_recharge")
    expected = recharge["mean_in"].iloc[0] * MM_PER_DAY / CATCHMENT_AREA
    np.testing.assert_allclose(bars[0].get_y() + bars[0].get_height(), expected)
    domain = budget.water_budget(run, zone="domain")
    assert domain.axes[1].patches[0].get_y() + domain.axes[1].patches[
        0
    ].get_height() == pytest.approx(2.0 * recharge["mean_in"].iloc[0] * MM_PER_DAY / DOMAIN_AREA)


def test_water_budget_draws_both_sides_and_one_colour_per_term(run):
    fig = budget.water_budget(run)
    assert len(fig.axes) == 2
    steps, means = fig.axes
    terms = list(dict.fromkeys(budget.water_budget_table(run)["term"]))
    # the two sides of every term, each before and after the gap
    assert len(steps.collections) == 2 * 2 * len(terms)
    # the inflow side is stacked above zero, the outflow side below
    for rank in range(0, len(steps.collections), 4):
        entering, leaving = (
            steps.collections[rank : rank + 2],
            steps.collections[rank + 2 : rank + 4],
        )
        assert min(np.nanmin(one.get_paths()[0].vertices[:, 1]) for one in entering) >= 0.0
        assert max(np.nanmax(one.get_paths()[0].vertices[:, 1]) for one in leaving) <= 0.0
    labels = [h.get_label() for h in steps.get_legend_handles_labels()[0]]
    assert labels == [budget.label_of(t) for t in terms]
    assert "Across the divide" in labels
    assert "mm day" in steps.get_ylabel()
    legend_colours = [
        tuple(np.asarray(h.get_facecolor()).reshape(-1))
        for h in steps.get_legend_handles_labels()[0]
    ]
    bar_colours = [tuple(np.asarray(p.get_facecolor()).reshape(-1)) for p in means.patches]
    assert len(means.patches) == len(terms)
    # one colour per term, the same in the two panels, never shared by two terms
    assert len(set(legend_colours)) == len(terms)
    assert bar_colours == legend_colours
    # the drain and the drain to mover share a colour name but not a colour
    colours = budget.term_colours(["budget_drain", "budget_drain_to_mover"])
    assert colours["budget_drain"] != colours["budget_drain_to_mover"]
    # the mean panel shows both sides: the bar spans from -mean_out to mean_in
    table = budget.water_budget_table(run)
    for patch, term in zip(means.patches, terms, strict=True):
        held = one_term(table, term)
        factor = MM_PER_DAY / CATCHMENT_AREA
        assert patch.get_y() == pytest.approx(-held["mean_out"].iloc[0] * factor)
        assert patch.get_height() == pytest.approx(
            (held["mean_in"].iloc[0] + held["mean_out"].iloc[0]) * factor
        )
    assert "positive enters" in means.get_xlabel()


def test_water_budget_in_m3_per_second(run):
    fig = budget.water_budget(run, unit="m3/s")
    means = fig.axes[1]
    assert "m$^3$ s$^{-1}$" in means.get_ylabel()
    table = budget.water_budget_table(run)
    recharge = one_term(table, "budget_recharge")
    assert means.patches[0].get_y() + means.patches[0].get_height() == pytest.approx(
        recharge["mean_in"].iloc[0]
    )


def test_an_unknown_zone_or_unit_is_refused(run):
    with pytest.raises(
        DisplayError, match="no zone 'nonsense'.*use one of catchment, domain"
    ) as err:
        budget.water_budget_table(run, zone="nonsense")
    assert err.value.code == "E700"
    with pytest.raises(DisplayError, match="did you mean mm/day") as err:
        budget.water_budget(run, unit="mm/d")
    assert err.value.code == "E700"


def test_a_zone_without_rows_in_the_table_is_refused(tmp_path):
    found = make_run(tmp_path / "no_catchment_rows")
    write_basin(found)
    write_budgets(found, ("domain",))
    with pytest.raises(DisplayError, match="holds no 'catchment' rows"):
        budget.water_budget_table(found, zone="catchment")
    # without a delineated catchment the run is read over the domain
    plain = make_run(tmp_path / "no_catchment")
    write_budgets(plain, ("domain",))
    assert budget.water_budget_table(plain).attrs["zone"] == "domain"


def test_water_budget_table_refuses_a_run_without_budgets(tmp_path):
    found = make_run(tmp_path / "no_budget")
    (found.path / "tables" / "budgets.parquet").unlink()
    with pytest.raises(DisplayError, match="kept no budget term"):
        budget.water_budget_table(found)


def test_water_budget_of_a_steady_run_draws_only_the_means(tmp_path):
    steady = make_run(tmp_path / "steady")
    ends, bounds, _ = time_of()
    store = FolderStore(
        steady.path,
        steady.run_id,
        n_cells=N_CELLS,
        n_layers=N_LAYERS,
        precision="exact",
        n_time=len(ends),
    )
    store.write_time(ends, bounds, np.ones(len(ends), dtype=np.int8))  # every period steady
    write_budgets(steady, ("domain",))
    fig = budget.water_budget(steady)
    assert len(fig.axes) == 1
    assert len(fig.axes[0].patches) == 5  # the five bars of the mean panel, no divide term


def test_budget_error_table_and_figure_keep_the_solute_name(run):
    table = budget.budget_error_table(run)
    assert list(table.columns) == ["start", "end", "quantity", "percent_error"]
    water = table[table["quantity"] == "water"].sort_values("start")
    np.testing.assert_allclose(water["percent_error"], WATER_ERROR)
    fig = budget.budget_error(run)
    assert len(fig.axes) == 2  # water, then the solute
    assert fig.axes[0].get_ylabel() == "Closure error (%)"
    drawn = fig.axes[0].patches[0].get_path().vertices[:, 1]
    np.testing.assert_allclose(np.unique(drawn), np.unique(np.append(WATER_ERROR, 0.0)))
    # the solute keeps the name the project writes, not a capitalized one
    assert "NO3" in fig.axes[1].get_title(loc="left")
    assert "No3" not in fig.axes[1].get_title(loc="left")


def test_budget_error_refuses_a_run_without_a_listing(tmp_path):
    found = make_run(tmp_path / "no_listing")
    with pytest.raises(DisplayError, match="no mass_balance table"):
        budget.budget_error(found)


def test_a_period_before_a_gap_keeps_its_whole_step():
    ax = theme.new_figure()[1][0, 0]
    budget.fill_step(ax, np.arange(5.0), np.zeros(4), np.array([1.0, 1.0, np.nan, 1.0]), "k", "a")
    spans = [np.ptp(one.get_paths()[0].vertices[:, 0]) for one in ax.collections]
    assert spans == [2.0, 1.0]
    assert len(ax.get_legend_handles_labels()[0]) == 1


def test_a_catchment_that_is_the_whole_domain_has_no_divide(run, monkeypatch):
    whole = zone_cells(run, "domain")
    monkeypatch.setattr(budget, "zone_cells", lambda run, zone="catchment": whole)
    assert budget.DIVIDE_TERM not in set(budget.water_budget_table(run)["term"])
