"""The figures of a site before any solve: maps, records, climate, inventory, card.

Each test builds a synthetic `Site` and a `data` dict of `Loaded` records in memory, the
same two arguments the functions of `figures/site.py` take, and states the law it checks.
"""

from __future__ import annotations

import dataclasses
from typing import Annotated

import numpy as np
import pandas as pd
import pytest
from matplotlib.figure import Figure

from hydromodpy.data.geology import GeologyLoaded
from hydromodpy.data.source import Loaded, Record
from hydromodpy.errors import DisplayError
from hydromodpy.figures import site as sf
from hydromodpy.figures import theme
from hydromodpy.runs.run import Run
from hydromodpy.terrain.dem import SyntheticDomain, synthetic_site

DAYS = pd.date_range("2000-01-01", periods=30, freq="D")
STAMPS = DAYS.to_numpy().astype("datetime64[s]")
VALUES = np.linspace(0.01, 0.05, 30)


@pytest.fixture
def site():
    """A synthetic 1 km x 1 km site, named, with an outlet and its watershed polygon."""
    base = synthetic_site(
        SyntheticDomain(
            size=(1000.0, 1000.0),
            cells=(20, 20),
            shape="linear",
            base_elevation=20.0,
            right_to_left_amplitude=5.0,
        ),
        crs="EPSG:2154",
    )
    return dataclasses.replace(
        base, name="demo", outlet=(900.0, 500.0), polygons={"watershed": base.outline}
    )


def rec(
    variable,
    station,
    values,
    unit="m3/s",
    x=500.0,
    y=500.0,
    crs="EPSG:2154",
    source="file",
    stamps=None,
):
    """One record of `station`, over the 30 days by default or over `stamps`, in the given unit and CRS."""
    return Record(
        stamps=STAMPS if stamps is None else stamps,
        values=np.asarray(values, dtype=float),
        unit=unit,
        source=source,
        variable=variable,
        station_id=station,
        x=x,
        y=y,
        crs=crs,
    )


@pytest.fixture
def data():
    """Loaded sources: two gauges, one ONDE station, water quality in two parameters, climate."""
    gapped = VALUES.copy()
    gapped[10:13] = np.nan
    return {
        "discharge": Loaded(
            "discharge",
            records=(
                rec("discharge", "A", gapped),
                rec("discharge", "B", 2 * VALUES, x=600.0, y=600.0),
            ),
        ),
        "flow_state": Loaded(
            "flow_state", records=(rec("flow_state", "ONDE1", [1, 2, 3, 4, 5] * 6, unit="code"),)
        ),
        "water_quality": Loaded(
            "water_quality",
            records=(
                rec("water_quality", "WQ1", 100 * VALUES, unit="mg/L", x=700.0, y=700.0),
                rec("NO3", "WQ1", 80 * VALUES, unit="mg/L", x=700.0, y=700.0),
                rec("NO3", "WQ2", 60 * VALUES, unit="mg/L", x=800.0, y=800.0),
            ),
        ),
        "precipitation": Loaded(
            "precipitation",
            records=(
                rec("precipitation", "RAIN", np.full(30, 2.0), unit="mm/day", x=500.0, y=900.0),
            ),
        ),
        "pet": Loaded(
            "pet", records=(rec("pet", "PET", np.full(30, 1.0), unit="mm/day", x=500.0, y=900.0),)
        ),
    }


# -- the maps -----------------------------------------------------------------------------------


def test_the_relief_and_the_streams_of_a_flat_site(site, data):
    import geopandas as gpd
    from shapely.geometry import LineString

    assert len(sf.site_map(site, data).axes) == 2  # the map and its colour bar
    with pytest.raises(DisplayError, match="E700: no stream to draw"):
        sf.site_map(site, data, show="streams")
    lines = gpd.GeoDataFrame(geometry=[LineString([(0, 0), (900, 500)])], crs="EPSG:2154")
    held = data | {"hydrography": Loaded("hydrography", features=lines)}
    shade = sf.site_map(site, held, show="streams").axes[0].images[0]
    assert shade.get_clim() == (0.0, 1.0)  # else the shade of a flat site is black


def test_the_months_weigh_every_station_the_same():
    rain = Loaded(
        "precipitation",
        records=tuple(
            rec("precipitation", name, np.full(30, value), unit="mm/day")
            for name, value in (("A", 1.0), ("B", 2.0), ("C", 6.0))
        ),
    )
    assert np.nanmax(sf.monthly_of(rain)) == pytest.approx(3.0)


def test_an_unknown_show_is_refused(site, data):
    with pytest.raises(DisplayError, match="E701: no map 'karst'"):
        sf.site_map(site, data, show="karst")


def test_the_map_carries_stations_by_kind_the_outlet_and_a_scale_bar(site, data):
    fig = sf.site_map(site, data, show="relief")
    ax = fig.axes[0]
    labels = [t.get_text() for t in ax.get_legend().get_texts()]
    assert {"Discharge", "Intermittence (ONDE)", "Water quality", "Outlet"} <= set(labels)
    marks = [c for c in ax.collections if c.get_offsets() is not None and len(c.get_offsets())]
    assert marks  # the station markers are drawn


def test_the_geology_map_groups_the_small_units_and_names_them(site, data):
    import geopandas as gpd
    from shapely.geometry import box

    frame = gpd.GeoDataFrame(
        {"zone": ["1", "2", "3"]},
        geometry=[box(0, 0, 600, 1000), box(600, 0, 990, 1000), box(990, 0, 1000, 1000)],
        crs="EPSG:2154",
    )
    data["geology"] = GeologyLoaded(
        "geology", features=frame, code_field="zone", values={"1": "Sand", "2": "Clay"}
    )
    fig = sf.site_map(site, data, show="geology")
    labels = [t.get_text() for t in fig.legends[0].get_texts()]
    assert labels == ["Sand", "Clay", "Other"]  # the unit under 2 % is grouped into Other


def test_the_geology_map_without_geology_is_refused(site, data):
    with pytest.raises(DisplayError, match="E700: \\[data.geology\\] loaded nothing"):
        sf.site_map(site, data, show="geology")


# -- the records --------------------------------------------------------------------------------


def test_two_stations_share_one_panel_and_the_unit_is_on_the_axis(site, data):
    fig = sf.records(site, data, "discharge")
    assert len(fig.axes) == 1
    ax = fig.axes[0]
    assert len(ax.lines) == 2  # one line per station
    assert "m$^3$ s$^{-1}$" in ax.get_ylabel()
    labels = [t.get_text() for t in ax.get_legend().get_texts()]
    assert labels == ["A", "B"]


def test_above_three_stations_each_gets_its_panel(site, data):
    many = Loaded(
        "discharge",
        records=tuple(
            rec("discharge", f"S{i}", VALUES, x=100.0 + 100 * i, y=100.0) for i in range(5)
        ),
    )
    fig = sf.records(site, {"discharge": many}, "discharge")
    assert len(fig.axes) == 5


def test_the_gaps_of_a_record_are_left_open(site, data):
    fig = sf.records(site, data, "discharge")
    line = next(one for one in fig.axes[0].lines if "A" == one.get_label())
    assert np.isnan(line.get_ydata()[10:13]).all()  # NaN breaks the line, it is not filled


def test_the_intermittence_draws_the_state_of_each_visit_as_dots(site, data):
    fig = sf.records(site, data, "flow_state")
    ax = fig.axes[0]
    assert len(ax.collections) == 1  # one scatter of the visits
    assert [t.get_text() for t in ax.get_yticklabels()] == [
        "Dry",
        "Invisible",
        "Low",
        "Acceptable",
        "Visible",
    ]


def test_the_water_quality_draws_one_panel_per_parameter(site, data):
    fig = sf.records(site, data, "water_quality")
    assert len(fig.axes) == 2  # water_quality and NO3
    titles = [ax.get_title(loc="left").split(") ")[-1] for ax in fig.axes]
    assert sorted(titles) == ["NO3", "water_quality"]


def test_the_records_of_an_unloaded_variable_are_refused(site, data):
    with pytest.raises(DisplayError, match="E700: no temperature record is loaded"):
        sf.records(site, data, "temperature")


# -- the climate --------------------------------------------------------------------------------


def test_the_monthly_means_and_the_yearly_total(site, data):
    monthly = sf.monthly_of(data["precipitation"])
    assert monthly[0] == pytest.approx(2.0) and np.isnan(monthly[1:]).all()
    assert sf.yearly_total(monthly) == pytest.approx(2.0 * 31.0)
    # a series over two months averages per month
    stamps = pd.date_range("2000-01-15", periods=40, freq="D").to_numpy().astype("datetime64[s]")
    loaded = Loaded(
        "precipitation",
        records=(
            Record(
                stamps=stamps,
                values=np.where(np.arange(40) < 20, 3.0, 1.0),
                unit="mm/day",
                source="file",
                variable="precipitation",
                station_id="R",
            ),
        ),
    )
    monthly = sf.monthly_of(loaded)
    assert monthly[0] == pytest.approx(3.0 * 17 / 17)  # January: 17 days at 3 mm/day
    assert monthly[1] == pytest.approx((3.0 * 3 + 1.0 * 20) / 23)  # February mixes both


def test_the_climate_figure_draws_both_variables_and_the_totals(site, data):
    fig = sf.climate_summary(site, data)
    ax = fig.axes[0]
    assert len(ax.patches) == 24  # 12 months of precipitation and of PET
    # the bars hold the mean daily rate of each month, not any other number
    assert ax.patches[0].get_height() == pytest.approx(2.0)  # January precipitation
    assert ax.patches[12].get_height() == pytest.approx(1.0)  # January PET
    right = ax.get_title(loc="right")
    assert "mm/yr" not in right  # 30 days of January are not a year
    assert "Jan" in right and "62" in right  # the title says which months the total covers


def test_the_climate_title_gives_the_yearly_total_when_the_twelve_months_are_there(site):
    year = pd.date_range("2000-01-01", "2000-12-31", freq="D")
    stamps = year.to_numpy().astype("datetime64[s]")
    loaded = Loaded(
        "precipitation",
        records=(
            Record(
                stamps=stamps,
                values=np.full(year.size, 1.0),
                unit="mm/day",
                source="file",
                variable="precipitation",
                station_id="R",
            ),
        ),
    )
    fig = sf.climate_summary(site, {"precipitation": loaded})
    right = fig.axes[0].get_title(loc="right")
    assert f"P {sf.yearly_total(np.ones(12)):.0f} mm/yr" in right  # 365.25 mm at 1 mm/day
    heights = [p.get_height() for p in fig.axes[0].patches]
    assert heights == [pytest.approx(1.0)] * 12  # every month holds the same rate


def test_the_climate_without_any_climate_data_is_refused(site):
    with pytest.raises(DisplayError, match="E700: neither \\[data.precipitation\\] nor"):
        sf.climate_summary(site, {})


# -- the inventory and the card -----------------------------------------------------------------


def test_the_station_inventory(site, data):
    table = sf.stations(site, data)
    assert list(table.columns) == [
        "kind",
        "id",
        "name",
        "x",
        "y",
        "first",
        "last",
        "values",
        "missing",
        "source",
    ]
    assert len(table) == 8
    gauge = table[(table["kind"] == "discharge") & (table["id"] == "A")].iloc[0]
    assert gauge["first"] == "2000-01-01" and gauge["last"] == "2000-01-30"
    assert gauge["values"] == 30 and gauge["missing"] == pytest.approx(3 / 30, abs=1e-3)
    assert gauge["source"] == "file"
    nitrate = table[(table["kind"] == "water_quality") & (table["name"] == "NO3")]
    assert len(nitrate) == 2  # one row per station of the parameter


def test_the_inventory_reprojects_the_coordinates_to_the_site(site, data):
    from pyproj import Transformer

    data["discharge"] = Loaded(
        "discharge", records=(rec("discharge", "W", VALUES, x=-1.7, y=48.1, crs="EPSG:4326"),)
    )
    table = sf.stations(site, data)
    x, y = Transformer.from_crs("EPSG:4326", "EPSG:2154", always_xy=True).transform(-1.7, 48.1)
    row = table.iloc[0]
    assert row["x"] == pytest.approx(x, abs=1e-6) and row["y"] == pytest.approx(y, abs=1e-6)


def test_the_card_draws_the_map_beside_its_table(site, data):
    fig = sf.site_card(site, data)
    assert len(fig.axes) >= 2
    texts = [t.get_text() for t in fig.axes[1].texts]
    assert "Area" in texts and "Drainage density" in texts
    assert any("km²" in t for t in texts)


# -- the defects of the verifier: the numbers themselves -----------------------------------------


def raster_geology(codes, labels, shape=(20, 20), cell=50.0):
    """A raster geology over the 1 km2 site: `codes` is the (rows, cols) array of class codes."""
    from hydromodpy.terrain.dem import Raster

    values = np.asarray(codes, dtype=float)
    transform = (cell, 0.0, 0.0, 0.0, -cell, 1000.0)
    return GeologyLoaded(
        "geology", rasters=(Raster(values, transform, "EPSG:2154", None),), values=labels
    )


def test_the_raster_geology_has_one_colour_per_class_and_no_data_only_for_no_data(site):
    from matplotlib.colors import to_rgba

    codes = np.where(np.arange(20)[None, :] < 10, 1, 2)  # 1 left, 2 right, on 20 x 20 pixels
    codes[0, 0] = 0  # a pixel with no class
    fig = sf.site_map(
        site, {"geology": raster_geology(codes, {"1": "Sand", "2": "Clay"})}, show="geology"
    )
    drawn = fig.axes[0].images[0]
    assert drawn.get_interpolation() == "nearest"  # bilinear would invent classes at edges
    assert drawn.cmap.N == 2  # one colour per class, whatever their number
    assert list(drawn.cmap.colors) == list(theme.Style().series_colours[:2])
    assert len(drawn.norm.boundaries) == 3  # two bins, one per class
    assert to_rgba(drawn.cmap(drawn.norm(1.0))) == to_rgba(
        theme.Style().series_colours[0]
    )  # class 1 keeps its colour
    assert to_rgba(drawn.cmap.get_bad()) == to_rgba(
        theme.Style().colours.no_data
    )  # no-data for no-data only
    labels = [t.get_text() for t in fig.legends[0].get_texts()]
    assert labels == ["Sand", "Clay"]


def test_the_raster_geology_with_one_class_draws_it_not_the_no_data_colour(site):
    from matplotlib.colors import to_rgba

    codes = np.full((20, 20), 5.0)
    codes[0, :] = 0
    fig = sf.site_map(site, {"geology": raster_geology(codes, {"5": "Granite"})}, show="geology")
    drawn = fig.axes[0].images[0]
    assert drawn.cmap.N == 1 and drawn.cmap.colors == [theme.Style().series_colours[0]]
    assert to_rgba(drawn.cmap(drawn.norm(5.0))) == to_rgba(theme.Style().series_colours[0])
    assert [t.get_text() for t in fig.legends[0].get_texts()] == ["Granite"]


def test_the_vector_geology_draws_each_polygon_with_its_holes(site):
    import geopandas as gpd
    from matplotlib.colors import to_rgba
    from shapely.geometry import box

    holed = box(0, 0, 1000, 1000).difference(box(400, 400, 600, 600))  # Sand with a hole
    frame = gpd.GeoDataFrame(
        {"zone": ["1", "2"]},
        geometry=[holed, box(400, 400, 600, 600)],  # Clay fills the hole of Sand
        crs="EPSG:2154",
    )
    geology = GeologyLoaded(
        "geology", features=frame, code_field="zone", values={"1": "Sand", "2": "Clay"}
    )
    fig = sf.site_map(site, {"geology": geology}, show="geology")
    ax = fig.axes[0]
    assert len(ax.patches) == 2  # one PathPatch per polygon, not one flat fill per unit
    small, big = sorted(ax.patches, key=lambda p: len(p.get_path().vertices))
    assert len(big.get_path().vertices) == 10  # 5 points of the exterior ring + 5 of the hole
    assert to_rgba(big.get_facecolor()) == to_rgba(theme.Style().series_colours[0])
    assert to_rgba(small.get_facecolor()) == to_rgba(theme.Style().series_colours[1])
    assert [t.get_text() for t in fig.legends[0].get_texts()] == ["Sand", "Clay"]


def test_the_card_geology_reads_the_vector_shares(site, data):
    import geopandas as gpd
    from shapely.geometry import box

    frame = gpd.GeoDataFrame(
        {"zone": ["1", "2"]},
        geometry=[box(0, 0, 600, 1000), box(600, 0, 1000, 1000)],
        crs="EPSG:2154",
    )
    data["geology"] = GeologyLoaded(
        "geology", features=frame, code_field="zone", values={"1": "Sand", "2": "Clay"}
    )
    value = dict(sf._card_rows(site, data, sf.OverviewFigures()))["Geology"]
    assert "Sand 60 %" in value and "Clay 40 %" in value  # the shares of the catchment


def test_the_card_geology_reads_the_raster_classes_too(site, data):
    codes = np.where(np.arange(20)[None, :] < 12, 1, 2)  # 240 pixels of 1, 160 of 2
    data["geology"] = raster_geology(codes, {"1": "Sand", "2": "Clay"})
    value = dict(sf._card_rows(site, data, sf.OverviewFigures()))["Geology"]
    assert "Sand 60 %" in value and "Clay 40 %" in value  # the class counts inside the outline


def test_the_card_wraps_long_names_and_says_how_many_units_are_left_out(site, data):
    import geopandas as gpd
    from shapely.geometry import box

    zones, labels = [], {}
    for i in range(6):  # six units of 1/6 of the catchment each, with long BRGM-style names
        zones.append(box(i * 1000 / 6, 0, (i + 1) * 1000 / 6, 1000))
        labels[str(i + 1)] = f"Granite et granodiorite alteres numero {i + 1} du socle regional"
    frame = gpd.GeoDataFrame(
        {"zone": [str(i + 1) for i in range(6)]}, geometry=zones, crs="EPSG:2154"
    )
    data["geology"] = GeologyLoaded("geology", features=frame, code_field="zone", values=labels)
    value = dict(sf._card_rows(site, data, sf.OverviewFigures()))["Geology"]
    lines = value.split("\n")
    assert len(lines) > 4  # each unit wraps on its own line(s), the value does not run off
    assert any("and 2 more units" in line for line in lines)  # the units left out are counted
    assert all(len(line) <= sf.CARD_WRAP for line in lines)


def test_the_card_numbers_are_the_hand_worked_ones(site, data):
    rows = dict(sf._card_rows(site, data, sf.OverviewFigures()))
    assert rows["Area"] == "1.00 km²"  # the 1000 m x 1000 m watershed
    assert rows["Altitude"] == "20 to 25 m"  # the plane of the synthetic DEM
    assert rows["Mean slope"] == "0.5 %"  # 5 m over 1000 m
    assert rows["Stream length"] == "not loaded"  # no hydrography in `data`


def test_the_card_counts_a_stream_line_once(site, data):
    import geopandas as gpd
    from shapely.geometry import LineString

    lines = gpd.GeoDataFrame(
        geometry=[
            LineString([(100, 100), (900, 100)]),
            LineString([(100, 100), (900, 100)]),  # the same line twice, as a clip can give
            LineString([(100, 500), (900, 500)]),
        ],
        crs="EPSG:2154",
    )
    data["hydrography"] = Loaded("hydrography", features=lines)
    rows = dict(sf._card_rows(site, data, sf.OverviewFigures()))
    assert rows["Stream length"] == "1.6 km"  # the union, 2 x 800 m, not the sum 2.4 km
    assert rows["Drainage density"] == "1.60 km/km²"


def test_the_share_missing_counts_days_for_a_daily_or_finer_record(site):
    hourly = pd.date_range("2000-01-01", periods=10 * 24, freq="h")
    kept = hourly[
        ~hourly.day.isin((4, 5, 6, 7, 8))
    ]  # days 4 to 8 absent: 5 days of 10 without a value
    table = sf.stations(
        site,
        {
            "discharge": Loaded(
                "discharge",
                records=(
                    rec(
                        "discharge",
                        "H",
                        np.ones(kept.size),
                        stamps=kept.to_numpy().astype("datetime64[s]"),
                    ),
                ),
            )
        },
    )
    assert table.iloc[0]["missing"] == pytest.approx(0.5)
    twice = pd.date_range("2000-01-01", periods=20, freq="12h")  # two samples a day over 10 days
    kept = twice[twice.day.isin((1, 3, 5, 7, 10))]  # two samples a day on 5 days out of 10
    table = sf.stations(
        site,
        {
            "discharge": Loaded(
                "discharge",
                records=(
                    rec(
                        "discharge",
                        "T",
                        np.ones(kept.size),
                        stamps=kept.to_numpy().astype("datetime64[s]"),
                    ),
                ),
            )
        },
    )
    assert table.iloc[0]["missing"] == pytest.approx(0.5)


def test_the_share_missing_is_nan_for_an_irregular_record(site):
    weekly = pd.date_range("2000-01-01", periods=10, freq="7D")
    table = sf.stations(
        site,
        {
            "discharge": Loaded(
                "discharge",
                records=(
                    rec(
                        "discharge",
                        "W",
                        np.ones(10),
                        stamps=weekly.to_numpy().astype("datetime64[s]"),
                    ),
                ),
            )
        },
    )
    assert np.isnan(table.iloc[0]["missing"])  # a weekly record has no day share
    table = sf.stations(
        site,
        {
            "discharge": Loaded(
                "discharge", records=(rec("discharge", "S", np.ones(1), stamps=STAMPS[:1]),)
            )
        },
    )
    assert np.isnan(table.iloc[0]["missing"])  # one sample has no step


def test_a_line_breaks_where_the_record_has_no_sample_for_long(site):
    stamps = np.concatenate(
        [
            pd.date_range("2000-01-01", periods=10, freq="D"),
            pd.date_range("2000-06-01", periods=10, freq="D"),
        ]
    ).astype("datetime64[s]")
    loaded = Loaded("discharge", records=(rec("discharge", "G", np.arange(20.0), stamps=stamps),))
    fig = sf.records(site, {"discharge": loaded}, "discharge")
    line = fig.axes[0].lines[0]
    assert len(line.get_xdata()) == 21  # a NaN point is inserted at the 5-month gap
    assert np.isnan(line.get_ydata()).sum() == 1  # so the line stays open there, it does not bridge


def test_a_scattered_record_is_drawn_with_dots_and_no_line(site):
    monthly = pd.date_range("2000-01-31", periods=12, freq="ME").to_numpy().astype("datetime64[s]")
    wq = Loaded(
        "water_quality",
        records=(
            rec("NO3", "WQ1", np.arange(12.0) + 10, unit="mg/L", stamps=monthly),
            rec(
                "NO3", "WQ2", np.arange(12.0) + 20, unit="mg/L", stamps=STAMPS[:12], source="other"
            ),
        ),
    )
    fig = sf.records(site, {"water_quality": wq}, "water_quality")
    lines = {line.get_label(): line for line in fig.axes[0].lines}
    assert (
        lines["WQ1"].get_linestyle().lower() == "none" and lines["WQ1"].get_marker() == "o"
    )  # monthly: dots
    assert lines["WQ2"].get_linestyle() == "-"  # daily: a line


def test_two_records_with_one_id_are_both_drawn_and_named_by_id_and_source(site):
    loaded = Loaded(
        "discharge",
        records=(
            rec("discharge", "A", VALUES, source="file"),
            rec("discharge", "A", 2 * VALUES, source="hubeau"),
        ),
    )
    fig = sf.records(site, {"discharge": loaded}, "discharge")
    labels = [line.get_label() for line in fig.axes[0].lines]
    assert len(fig.axes[0].lines) == 2
    assert labels == ["A (file)", "A (hubeau)"]


def test_the_intermittence_dots_carry_the_state_of_each_visit(site, data):
    from matplotlib.colors import to_rgba
    from matplotlib.dates import date2num

    fig = sf.records(site, data, "flow_state")
    coll = fig.axes[0].collections[0]
    values = np.asarray([1, 2, 3, 4, 5] * 6)
    offsets = coll.get_offsets()
    assert np.allclose(offsets[:, 0], date2num(pd.to_datetime(STAMPS)))  # x is the visit date
    assert np.allclose(offsets[:, 1], values)  # y is the state of the visit
    named = theme.Style().colours
    colours = {code: to_rgba(getattr(named, key)) for code, _label, key in sf.ONDE_STATES}
    for point, value in enumerate(values):
        assert to_rgba(coll.get_facecolors()[point]) == colours[int(value)]


def test_the_card_table_gets_the_height_its_rows_need(site, data):
    base = synthetic_site(
        SyntheticDomain(
            size=(2000.0, 500.0),
            cells=(40, 10),
            shape="linear",
            base_elevation=20.0,
            right_to_left_amplitude=5.0,
        ),
        crs="EPSG:2154",
    )
    wide = dataclasses.replace(base, name="wide", polygons={"watershed": base.outline})
    for one in (site, wide):  # a square domain and a wide one
        fig = sf.site_card(one, data)
        rows = sf._card_rows(one, data, sf.OverviewFigures())
        card_ax = next(ax for ax in fig.axes if len(ax.texts) > 3)
        fig.draw_without_rendering()
        height_in = card_ax.get_position().height * fig.get_size_inches()[1]
        assert height_in >= 0.85 * theme.Style().card_row_height * sf._n_lines(rows)


def test_every_option_of_the_site_figures_carries_a_sentence():
    import inspect
    from typing import get_args, get_origin

    for function in (
        sf.site_map,
        sf.site_card,
        sf.records,
        sf.climate_summary,
        sf.stations,
        sf.id_card,
    ):
        for name, param in inspect.signature(function, eval_str=True).parameters.items():
            if param.annotation is inspect.Parameter.empty or name in ("site", "data", "run"):
                continue
            assert get_origin(param.annotation) is Annotated, f"{function.__name__}.{name}"
            assert isinstance(get_args(param.annotation)[1], str) and get_args(param.annotation)[1]


# -- the card of a run ----------------------------------------------------------------------------


def _with_parameters(run, frame) -> Run:
    """The run with a `parameters` table written beside its other tables."""
    from hydromodpy.runs.run import open as open_run

    frame.assign(run_id=run.run_id).to_parquet(run.path / "tables" / "parameters.parquet")
    return open_run(run.path)


def test_the_id_card_draws_the_routed_network_of_the_run(scratch):
    from matplotlib.collections import LineCollection

    from tests.unit.run_folders import make_run

    run = _with_budgets(make_run(scratch))  # holds stream_network, no observed one
    fig = sf.id_card(run)
    segments = [
        segment
        for coll in fig.axes[0].collections
        if isinstance(coll, LineCollection)
        for segment in coll.get_segments()
    ]
    assert [list(map(float, point)) for point in segments[0]] == [[5.0, 45.0], [5.0, 25.0]]
    assert [list(map(float, point)) for point in segments[1]] == [[5.0, 25.0], [5.0, 5.0]]


def test_the_id_card_draws_the_lakes(scratch):
    from matplotlib.collections import PolyCollection
    from matplotlib.colors import to_rgba

    from tests.unit.test_derive import make_derive_run

    run = make_derive_run(scratch)  # open_water on cell 11
    fig = sf.id_card(run)
    assert any(
        isinstance(coll, PolyCollection)
        and np.allclose(coll.get_facecolor()[0], to_rgba(theme.Style().colours.lake))
        for coll in fig.axes[0].collections
    )


def _with_budgets(run) -> Run:
    """The run with one budget row per period, as the solver writes them."""
    import pandas as pd

    from hydromodpy.runs.run import open as open_run

    frame = pd.DataFrame(
        {
            "run_id": [run.run_id] * 12,
            "timestep": list(range(12)),
            "zone_id": ["catchment"] * 12,
            "term": ["budget_recharge"] * 12,
            "flux_in": [1.0e-4] * 12,
            "flux_out": [0.0] * 12,
            "unit": ["m3 s-1"] * 12,
        }
    )
    frame.to_parquet(run.path / "tables" / "budgets.parquet")
    return open_run(run.path)


def test_the_id_card_gives_the_numbers_of_the_run(scratch):
    import pandas as pd

    from tests.unit.run_folders import make_run

    run = _with_budgets(
        _with_parameters(
            make_run(scratch),
            pd.DataFrame(
                {
                    "param_name": ["K", "Sy"],
                    "zone_id": ["catchment", "catchment"],
                    "value": [1.0e-4, 0.05],
                    "unit": ["m s-1", "1"],
                    "parameterization": ["value", "value"],
                    "valid_from": pd.to_datetime(["2002-01-01"] * 2, utc=True),
                    "origin": ["declared", "declared"],
                    "calibrated": [False, False],
                }
            ),
        )
    )
    balance = pd.DataFrame(
        {
            "run_id": [run.run_id] * 2,
            "timestep": [0, 1],
            "quantity": ["water", "water"],
            "total_in": [1.0, 1.0],
            "total_out": [1.0, 1.0],
            "storage_in": [0.0, 0.0],
            "storage_out": [0.0, 0.0],
            "percent_error": [-0.5, 1.25],
            "unit": ["m3 s-1", "m3 s-1"],
        }
    )
    balance.to_parquet(run.path / "tables" / "mass_balance.parquet")
    from hydromodpy.runs.run import open as open_run

    run = open_run(run.path)
    rows = dict(sf._fact_rows(run))
    assert rows["Period"] == "2002-01-01 to 2002-12-31"
    assert rows["Steps"] == "12" and rows["Cells"] == "20" and rows["Layers"] == "3"
    assert rows["K"] == "0.0001 m s-1" and rows["Sy"] == "0.05"  # the unit "1" is not printed
    assert (
        rows["Budget error"] == f"{1.25:.2g} %"
    )  # the largest closure error of the water, 1.25 -> 1.2
    assert rows["NSE"] == "no record"  # the hand-made run names no gauge the solver follows
    fig = sf.id_card(run)
    texts = [t.get_text() for ax in fig.axes for t in ax.texts]
    assert "0.0001 m s-1" in texts and f"{1.25:.2g} %" in texts and "20" in texts


def test_a_parameter_given_as_a_map_says_map_and_its_range(scratch):
    import pandas as pd

    from hydromodpy.runs.zarr_store import FolderStore
    from tests.unit.run_folders import make_run

    run = _with_budgets(make_run(scratch))
    k = np.linspace(2.0e-4, 8.0e-4, 20)[None, :].repeat(3, axis=0)  # one value per cell, 3 layers
    FolderStore(run.path, run.run_id, n_cells=20, n_layers=3, precision="exact").write_field(
        "hydraulic_conductivity", k
    )
    run = _with_parameters(
        run,
        pd.DataFrame(
            {
                "param_name": ["K"],
                "zone_id": ["catchment"],
                "value": [np.nan],
                "unit": ["m s-1"],
                "parameterization": ["map"],
                "valid_from": pd.to_datetime(["2002-01-01"], utc=True),
                "origin": ["declared"],
                "calibrated": [False],
            }
        ),
    )
    rows = dict(sf._fact_rows(run))
    assert rows["K"] == f"map, {k.min():g} to {k.max():g} m s-1"
    fig = sf.id_card(run)
    assert any("map, 0.0002 to 0.0008 m s-1" == t.get_text() for ax in fig.axes for t in ax.texts)


@pytest.mark.parametrize(
    ("months", "said"),
    [
        ([1, 2, 3, 10, 11, 12], "Oct-Mar"),
        ([1, 2, 5], "Jan-Feb, May"),
        ([12], "Dec"),
        ([m for m in range(1, 13) if m != 1], "Feb-Dec"),
    ],
)
def test_the_climate_total_names_the_months_it_holds(months, said):
    monthly = np.full(12, np.nan)
    monthly[np.array(months) - 1] = 1.0
    assert sf._total_text(monthly, "P").endswith(f"mm over {said}")
