"""The interactive figures of a run, on the hand-made run of `tests.unit.run_folders`.

The run is 5 x 4 cells of 10 m, 3 layers, 12 monthly periods of 2002, with `head[t, l, f] =
100 + 10 l + f`, `water_table_altitude[t, f] = 50 + t`, a ground of 60 m everywhere, a discharge of
2 m3/s at NANCON with two measures, and `budget_recharge[t, l, f] = (f + 1) * 2**-20 m3/s`, a flow
per cell shown in mm/day over the 100 m2 of a cell. The expected numbers are read from these
arrays by hand.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from hydromodpy.errors import DisplayError
from hydromodpy.figures import interactive, theme
from hydromodpy.figures.animations import animation
from hydromodpy.figures.interactive import MAX_CELLS, refuse_too_large
from hydromodpy.figures.request import write
from hydromodpy.figures.timeseries import middle_of, series, series_table
from hydromodpy.grid import Grid
from hydromodpy.runs.run import Run
from hydromodpy.runs.zarr_store import FolderStore
from tests.unit.run_folders import N_CELLS, N_LAYERS, make_run, water_table_altitude_of


@pytest.fixture(scope="module")
def scratch_dir() -> Path:
    """A folder on disk under HMP_TEST_SCRATCH_ROOT, shared by the tests of this file."""
    root = Path(os.environ.get("HMP_TEST_SCRATCH_ROOT", Path.home() / ".cache/hmp-test-scratch"))
    made = root / (uuid.uuid4().hex[:12] + "-fig")
    made.mkdir(parents=True)
    return made


@pytest.fixture(scope="module")
def run(scratch_dir: Path) -> Run:
    return make_run(scratch_dir / "interactive")


LAYER_OF = {"water_table_altitude": {}, "head": {"layer": 1}}


def line_grid() -> Grid:
    """A mesh of one row of 8 cells of 10 m, the shape a section suits better than an animation."""
    cols = 8
    vertices = np.asarray(
        [(c * 10.0, r * 10.0) for r in range(2) for c in range(cols + 1)], dtype=float
    )
    cells = np.asarray(
        [
            [
                r * (cols + 1) + c,
                r * (cols + 1) + c + 1,
                (r + 1) * (cols + 1) + c + 1,
                (r + 1) * (cols + 1) + c,
            ]
            for r in range(1)
            for c in range(cols)
        ],
        dtype=np.int64,
    )
    centres = np.asarray([((c + 0.5) * 10.0, 5.0) for c in range(cols)], dtype=float)
    return Grid(
        vertices=vertices,
        cells=cells,
        centres=centres,
        engine="regular",
        shape=(1, cols),
        crs="EPSG:2154",
        center_kind="cell_center",
    )


def test_the_interactive_map_names_the_cell_under_the_pointer(run: Run):
    fig = interactive.interactive_map(run, "water_table_altitude", time=0)
    assert len(fig.data) == 1
    mesh = fig.data[0]
    assert mesh.type == "mesh3d"
    # 16 active cells, 4 corners each: 32 triangles, 64 vertices, one hover text per vertex
    assert len(mesh.i) == 16 * 2
    assert len(mesh.x) == 16 * 4
    assert mesh.text[0].startswith("cell 0<br>")
    assert "ground: 60 m" in mesh.text[0]
    assert "water table: 50 m" in mesh.text[0]  # water_table_altitude[t=0] = 50 + 0
    assert np.allclose(mesh.intensity[::4], 50.0)  # one value per cell, repeated per corner
    assert "2002" in fig.layout.title.text or "January" in fig.layout.title.text


def test_a_dry_cell_says_dry_in_the_hover(scratch_dir: Path):
    run = make_run(scratch_dir / "dry")
    store = FolderStore(
        run.path, run.run_id, n_cells=N_CELLS, n_layers=N_LAYERS, precision="exact", n_time=12
    )
    table = water_table_altitude_of(N_CELLS)
    table[:, 0] = np.nan  # cell 0 holds no water
    store.write_field("water_table_altitude", table)
    fig = interactive.interactive_map(run, "water_table_altitude", time=0)
    assert fig.data[0].text[0].startswith("cell 0<br>")
    assert "dry" in fig.data[0].text[0]  # the pointer says the cell is dry
    assert "water table: 50 m" in fig.data[0].text[4]  # cell 1, after the 4 corners of cell 0
    # the 2 triangles of the dry cell take the colour of no data, not one of the scale
    coloured, dry = fig.data
    assert (len(coloured.i), len(dry.i)) == (15 * 2, 2)
    assert list(dry.i) == [0, 0] and dry.intensity is None
    assert dry.color == theme.COLOURS["no_data"]


def test_the_interactive_map_uses_the_shown_unit_and_scale(run: Run):
    fig = interactive.interactive_map(run, "head", time=2, layer=1, limits=(110.0, 130.0))
    mesh = fig.data[0]
    assert mesh.cmin == 110.0 and mesh.cmax == 130.0
    # head[t, 1, f] = 110 + f on the 16 active cells
    assert np.allclose(mesh.intensity[::4], 110.0 + np.arange(16))
    assert (mesh.lighting.ambient, mesh.lighting.diffuse) == (1, 0)  # the colours of the bar


def test_an_unknown_layer_is_refused(run: Run):
    for figure in (interactive.interactive_map, interactive.map_3d):
        with pytest.raises(DisplayError, match="has 3 layers") as refused:
            figure(run, "head", time=0, layer=7)
        assert refused.value.code == "E700"
        assert "layer 7" in refused.value.message


def test_map_3d_keeps_the_elevations_in_metres_and_stretches_only_the_scene(run: Run):
    fig = interactive.map_3d(run, "water_table_altitude", time=3, exaggeration=2.0)
    assert len(fig.data) == 3
    ground, table, base = fig.data
    assert np.allclose(ground.z, 60.0)  # the ground is 60 m everywhere, in metres on the axis
    assert np.allclose(table.z, 53.0)  # the water table at period 3
    assert np.allclose(base.z, 30.0)  # layer_bottom of the last layer: 60 - 3*10
    scene = fig.layout.scene
    assert scene.zaxis.title.text == "Elevation (m)"
    # x span 40 m, y span 50 m, z span 30 m: only the z axis of the scene is stretched, by x2
    # plotly normalises the ratios, so the stretch reads in z against x
    assert np.isclose(scene.aspectratio.z / scene.aspectratio.x, 2.0 * 30.0 / 40.0)
    assert "x2" in fig.layout.title.text
    assert "cell 5" in table.text[0] or "cell 0" in table.text[0]
    # the plain surfaces carry no intensity: plotly would ignore their flat colour
    assert all(trace.intensity is None for trace in fig.data)
    # with two see-through surfaces the base of the model is drawn over the ground
    assert [trace.opacity for trace in fig.data] == [0.4, 1.0, 1.0]


@pytest.mark.parametrize("variable", ["water_table_altitude", "head"])
def test_every_vertex_of_a_3d_figure_has_its_three_coordinates(run: Run, variable: str):
    # plotly shows an empty page, without an error, when the lengths differ
    traces = [*interactive.map_3d(run, variable, time=0).data]
    traces += interactive.interactive_map(run, variable, time=0, **LAYER_OF[variable]).data
    for trace in traces:
        assert len(trace.x) == len(trace.y) == len(trace.z) == len(trace.text) == 16 * 4


def test_map_3d_colours_the_layers_in_the_shown_unit_on_one_scale(run: Run):
    fig = interactive.map_3d(run, "budget_recharge", time=0)
    assert len(fig.data) == N_LAYERS
    # budget_recharge[t, l, f] = (f + 1) * 2**-20 m3/s per cell, shown in mm/day over 100 m2
    expected = (np.arange(16) + 1.0) * 2.0**-20 * 86_400_000.0 / 100.0
    for trace in fig.data:
        assert np.allclose(trace.intensity[::4], expected)
    # one colour scale for all the drawn layers, one colour bar on the last one
    assert fig.data[0].cmin == fig.data[2].cmin and fig.data[0].cmax == fig.data[2].cmax
    assert [bool(trace.showscale) for trace in fig.data] == [False, False, True]
    one = interactive.map_3d(run, "budget_recharge", time=0, layer=2)
    assert len(one.data) == 1
    assert bool(one.data[0].showscale)
    assert np.allclose(one.data[0].intensity[::4], expected)


def test_map_3d_refuses_a_field_without_layers(run: Run):
    with pytest.raises(DisplayError, match="one value per cell"):
        interactive.map_3d(run, "water_table_depth", time=0)


def test_a_mesh_too_large_for_a_browser_is_refused():
    refuse_too_large(MAX_CELLS)
    with pytest.raises(DisplayError, match=f"{MAX_CELLS + 1:,} cells") as refused:
        refuse_too_large(MAX_CELLS + 1)
    assert refused.value.code == "E700"
    assert "figures.map" in refused.value.message


def test_the_interactive_series_holds_every_period_and_puts_the_measure_in_the_middle(run: Run):
    fig = interactive.interactive_series(run, "discharge", "NANCON")
    assert [trace.type for trace in fig.data] == ["scatter", "scatter"]
    simulated, observed = fig.data
    table = series_table(run, "discharge", "NANCON")
    assert simulated.name == "simulated, NANCON"
    assert len(simulated.x) == 13  # the 12 starts and the end of the last period
    assert simulated.x[-1] == table["end"].iloc[-1]  # the last period is drawn to its end
    assert np.allclose(simulated.y, 2.0)
    assert simulated.line.shape == "hv"  # a value held over its period
    assert observed.name == "observed, NANCON"
    assert observed.mode == "markers"
    assert len(observed.y) == 12  # the two measures, averaged over the periods they fall in
    assert (pd.DatetimeIndex(observed.x) == pd.DatetimeIndex(middle_of(table))).all()
    assert fig.layout.xaxis.rangeslider.visible
    labels = [button.label for button in fig.layout.xaxis.rangeselector.buttons]
    assert labels == ["1m", "3m", "6m", "1y", "all"]
    # the unit of the axis is HTML: m$^3$ s$^{-1}$ becomes m<sup>3</sup> s<sup>-1</sup>
    assert fig.layout.yaxis.title.text == "Stream discharge (m<sup>3</sup> s<sup>-1</sup>)"


def test_the_interactive_series_on_a_log_scale(run: Run):
    fig = interactive.interactive_series(run, "discharge", "NANCON", scale="log")
    assert fig.layout.yaxis.type == "log"


def test_a_plotly_figure_is_saved_as_one_html_page(run: Run, tmp_path: Path):
    files = write(
        interactive.interactive_map(run, "water_table_depth"), tmp_path / "figures" / "depth"
    )
    assert [f.name for f in files] == ["depth.html"]
    page = files[0].read_text(encoding="utf-8")
    assert "plotly" in page and "mesh3d" in page
    assert 'src="https://cdn.plot.ly' not in page  # the page loads nothing from the web


def test_the_animation_writes_one_frame_per_kept_period(run: Run, tmp_path: Path):
    import PIL.Image

    files = animation(run, "head", tmp_path / "head.gif", every=2, seconds=0.5)
    gif = PIL.Image.open(files[0])
    assert gif.n_frames == 6  # 12 periods, one every 2
    assert gif.info["duration"] == 500  # ms a frame stays
    gif.close()


def test_the_animation_keeps_only_the_periods_between_two_days(run: Run, tmp_path: Path):
    import PIL.Image

    files = animation(run, "head", tmp_path / "spring.gif", period=("2002-03-01", "2002-06-30"))
    gif = PIL.Image.open(files[0])
    assert gif.n_frames == 4  # March to June, both included
    gif.close()


def test_the_animation_refuses_bad_options(run: Run, tmp_path: Path):
    with pytest.raises(DisplayError, match="every takes one saved period or more"):
        animation(run, "head", tmp_path / "a.gif", every=0)
    with pytest.raises(DisplayError, match="seconds takes a positive time"):
        animation(run, "head", tmp_path / "b.gif", seconds=-1)
    with pytest.raises(DisplayError, match="two days") as refused:
        animation(run, "head", tmp_path / "c.gif", period=("abc", "def"))
    assert refused.value.code == "E700"
    with pytest.raises(DisplayError, match="has 3 layers") as refused:
        animation(run, "head", tmp_path / "d.gif", layer=9)
    assert refused.value.code == "E700"


def test_the_animation_refuses_a_one_row_mesh(scratch_dir: Path, tmp_path: Path):
    run = make_run(scratch_dir / "line", grid=line_grid())
    store = FolderStore(run.path, run.run_id, n_cells=8, n_layers=N_LAYERS, precision="exact")
    store.root().attrs["structured_shape"] = [1, 8]
    with pytest.raises(DisplayError, match="figures.section") as refused:
        animation(run, "head", tmp_path / "line.gif")
    assert refused.value.code == "E700"
    assert "one row" in refused.value.message


def test_the_interactive_series_of_a_flow_is_the_static_one(run: Run):
    fig = interactive.interactive_series(run, "budget_recharge")
    static = series(run, "budget_recharge").axes[0].patches[0].get_data().values
    assert np.allclose(fig.data[0].y[:-1], static)
    # (f + 1) * 2**-20 m3/s in the 3 layers of the 16 active cells, over their 1600 m2
    assert fig.data[0].y[0] == pytest.approx(3 * 136 * 2.0**-20 / 1600.0 * 86_400_000.0)


def test_map_3d_of_a_run_with_a_dry_cell(scratch_dir: Path):
    run = make_run(scratch_dir / "dry3d")
    store = FolderStore(
        run.path, run.run_id, n_cells=N_CELLS, n_layers=N_LAYERS, precision="exact", n_time=12
    )
    table = water_table_altitude_of(N_CELLS)
    table[:, 0] = np.nan
    store.write_field("water_table_altitude", table)
    assert 0.0 < interactive.map_3d(run).layout.scene.aspectratio.z < 10.0


def test_the_animation_draws_the_seepage_of_each_period(run: Run, tmp_path: Path):
    import PIL.Image

    mask = run.field("seepage_mask").values
    assert (mask[0] != mask[-1]).any()  # the run seeps at its end only

    def frames(name, overlays):
        (file,) = animation(run, "head", tmp_path / name, every=11, overlays=overlays)
        gif = PIL.Image.open(file)
        out = []
        for rank in range(gif.n_frames):
            gif.seek(rank)
            out.append(np.asarray(gif.convert("RGB")).astype(int))
        gif.close()
        return out

    bare, wet = frames("bare.gif", ("outline",)), frames("wet.gif", ("outline", "seepage"))
    changed = [np.abs(a - b).max() > 30 for a, b in zip(bare, wet, strict=True)]
    assert changed == [bool((mask[t] == 1).any()) for t in (0, 11)]


def with_field(root: Path, name: str, values: np.ndarray) -> Run:
    run = make_run(root)
    store = FolderStore(
        run.path, run.run_id, n_cells=N_CELLS, n_layers=N_LAYERS, precision="exact", n_time=12
    )
    store.write_field(name, values)
    return run


def test_a_log_field_is_coloured_by_its_decades(scratch_dir: Path):
    k = np.tile(np.where(np.arange(N_CELLS) % 2, 1.0e-5, 1.0e-8), (N_LAYERS, 1))
    k[:, 2] = 1.0e-7
    run = with_field(scratch_dir / "logk", "hydraulic_conductivity", k)
    mesh = interactive.map_3d(run, "hydraulic_conductivity", layer=0).data[0]
    assert (mesh.cmin, mesh.cmax) == pytest.approx((-8.0, -5.0))
    assert np.allclose(mesh.intensity[:12:4], [-8.0, -5.0, -7.0])
    assert list(mesh.colorbar.ticktext) == ["1e-08", "1e-07", "1e-06", "1e-05"]


def test_a_category_with_one_class_present_keeps_its_colour(scratch_dir: Path):
    run = with_field(scratch_dir / "dryseep", "seepage_mask", np.zeros((12, N_CELLS)))
    mesh = interactive.interactive_map(run, "seepage_mask").data[0]
    assert (mesh.cmin, mesh.cmax) == (-0.5, 1.5)  # 0 sits in the middle of the first band
    stops, colours = zip(*mesh.colorscale)
    assert stops == (0.0, 0.5, 0.5, 1.0) and colours[0] == colours[1] != colours[2]
    assert len(mesh.colorbar.ticktext) == 2 and list(mesh.colorbar.tickvals) == [0, 1]


def test_map_3d_says_the_date_of_the_water_table(run: Run):
    assert "April 2002" in interactive.map_3d(run, time=3).layout.title.text


@pytest.mark.parametrize(
    "option", [{"layer": 1}, {"solute": "no3"}, {"limits": (0, 1)}, {"scale": "log"}]
)
def test_map_3d_refuses_to_colour_the_surfaces(run: Run, option: dict):
    with pytest.raises(DisplayError, match=f"{next(iter(option))} colour a layered field"):
        interactive.map_3d(run, **option)
