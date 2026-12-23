"""Build checks and stream free-end tests for the Voronoi mesh engine.

Covers the cheap build-time checks (domain area coverage, positive cell areas,
stream chain face-adjacency, imposed face-line conformity, and open lake-shore
warnings) on valid layouts and hand-broken meshes, plus streams ending inside
or crossing outside the domain in one, two, and three streams.
"""

from __future__ import annotations

import re
import warnings
from dataclasses import replace

import numpy as np
import pytest
from shapely.geometry import LineString, Polygon, box

from hydromodpy.errors import MeshError
from hydromodpy.grid import Chain, FaceTable, Grid, edge_between, geometry
from hydromodpy.mesh.inputs import LineFamily, MeshPlan, RasterGrid, SizeField
from hydromodpy.mesh.linework import resample_families
from hydromodpy.mesh.numbers import VoronoiNumbers
from hydromodpy.mesh.options import MeshOptions
from hydromodpy.mesh.quality import (
    AREA_TOLERANCE_REL,
    check_domain_coverage,
    check_imposed_faces,
    check_stream_chains,
)
from hydromodpy.mesh.voronoi import imposed_face_lines, voronoi
from hydromodpy.mesh.voronoi_constraints import place_constraints
from hydromodpy.mesh.voronoi_lines import SizeSampler, clip_families_to_domain, local_frame

CRS = "EPSG:2154"
# Lambert-93 offset so every test verifies that reported coordinates are in project CRS.
X0, Y0 = 350_000.0, 6_800_000.0
W, H = 240.0, 160.0
SIZE = 20.0
_XY_PATTERN = re.compile(r"\(([0-9]+\.[0-9]+), ([0-9]+\.[0-9]+)\)")


def _pt(x: float, y: float) -> tuple[float, float]:
    return (X0 + x, Y0 + y)


def _line(*points: tuple[float, float]) -> LineString:
    return LineString([_pt(x, y) for x, y in points])


def _ring(cx: float, cy: float, radius: float, n: int = 16) -> LineString:
    angles = np.linspace(0.0, 2.0 * np.pi, n, endpoint=False)
    pts = [_pt(cx + radius * np.cos(t), cy + radius * np.sin(t)) for t in angles]
    return LineString([*pts, pts[0]])


def _box_domain(w: float = W, h: float = H) -> Polygon:
    return box(X0, Y0, X0 + w, Y0 + h)


def _make_plan(
    families: tuple[LineFamily, ...],
    *,
    domain: Polygon | None = None,
    w: float = W,
    h: float = H,
    size: float = SIZE,
) -> tuple[MeshOptions, MeshPlan]:
    dom = _box_domain(w, h) if domain is None else domain
    xmin, ymin, xmax, ymax = dom.bounds
    dx = 10.0
    ncol = max(2, int(np.ceil((xmax - xmin) / dx)))
    nrow = max(2, int(np.ceil((ymax - ymin) / dx)))
    grid = RasterGrid(xmin, xmin + ncol * dx, ymin, ymin + nrow * dx, dx, dx, nrow, ncol, CRS)
    plan = MeshPlan(
        domain=dom,
        grid=grid,
        nominal_size=size,
        lines=tuple(sorted(families, key=lambda f: f.name)),
        size_field=SizeField(np.full((nrow, ncol), size), grid),
    )
    return MeshOptions(engine="voronoi", cell_size=size), plan


def _extract_xy(message: str) -> tuple[float, float]:
    match = _XY_PATTERN.search(message)
    assert match is not None, f"expected project-CRS (x, y) in message: {message!r}"
    return float(match.group(1)), float(match.group(2))


def _assert_one_line_e301(exc: MeshError, expected_xy: tuple[float, float], tol_m: float) -> None:
    text = str(exc)
    assert exc.code == "E301"
    assert "\n" not in text
    assert text.startswith("HMPY.E301:")
    x, y = _extract_xy(text)
    assert np.hypot(x - expected_xy[0], y - expected_xy[1]) <= tol_m, (
        f"reported ({x:.3f}, {y:.3f}) too far from expected {expected_xy}: {text}"
    )


def _drop_face_row(table: FaceTable, drop_index: int) -> FaceTable:
    keep = np.ones(len(table.family), dtype=bool)
    keep[drop_index] = False
    return FaceTable(
        names=table.names,
        family=table.family[keep],
        cell_a=table.cell_a[keep],
        cell_b=table.cell_b[keep],
        node_a=table.node_a[keep],
        node_b=table.node_b[keep],
        zone_left=table.zone_left[keep],
        zone_right=table.zone_right[keep],
    )


# -- table 1: valid layouts pass every build check --------------------------------------

VALID_LAYOUTS = [
    ("domain_only", ()),
    ("stream_chain", (LineFamily("rivers", "cell", (_line((0, 80), (120, 90), (W, 80)),)),)),
    (
        "geology_contact",
        (LineFamily("geology", "face", (_line((120, 0), (120, H)),), ("west",), ("east",)),),
    ),
    ("barrier", (LineFamily("barriers", "face", (_line((80, 40), (160, 120)),)),)),
    ("lake_shore", (LineFamily("lakes", "face", (_ring(120, 80, 45),), closed=True),)),
    (
        "combined",
        (
            LineFamily("rivers", "cell", (_line((20, 80), (120, 80), (220, 80)),)),
            LineFamily("geology", "face", (_line((120, 0), (120, H)),), ("west",), ("east",)),
            LineFamily("barriers", "face", (_line((180, 25), (180, 65)),)),
            LineFamily("lakes", "face", (_ring(60, 125, 25),), closed=True),
        ),
    ),
]


@pytest.mark.parametrize(("name", "families"), VALID_LAYOUTS, ids=[row[0] for row in VALID_LAYOUTS])
def test_valid_layouts_pass_all_build_checks(name: str, families: tuple[LineFamily, ...]) -> None:
    options, plan = _make_plan(families)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        grid = voronoi(options, plan)
    assert not [w for w in caught if issubclass(w.category, UserWarning)], [
        str(w.message) for w in caught
    ]
    check_domain_coverage(grid, plan.domain)
    check_stream_chains(grid)
    rel = abs(float(grid.area.sum()) - plan.domain.area) / plan.domain.area
    assert rel <= AREA_TOLERANCE_REL
    assert (grid.area > 0.0).all()
    if name in ("geology_contact", "barrier", "lake_shore"):
        resampled = resample_families(
            plan.lines, domain=plan.domain, size_field=plan.size_field
        ).families
        lines = {fam.name: fam.lines for fam in resampled if fam.intent == "face"}
        check_imposed_faces(grid, lines)


# -- table 2: hand-broken meshes, one refusal per check ---------------------------------


def _break_zero_area_cell():
    options, plan = _make_plan(())
    grid = voronoi(options, plan)
    vertices = grid.vertices.copy()
    cells = grid.cells.copy()
    row = cells[0][cells[0] >= 0]
    base = vertices[row[0]].copy()
    # Collapse cell 0 onto a single line segment so its area becomes zero.
    extra_idx = np.arange(len(vertices), len(vertices) + len(row), dtype=np.int32)
    collinear = np.vstack([base + np.array([float(k), 0.0]) for k in range(len(row))])
    vertices = np.vstack([vertices, collinear])
    cells[0, : len(row)] = extra_idx
    broken = Grid(vertices=vertices, cells=cells, centres=grid.centres, engine="voronoi")
    expected = tuple(grid.centres[0])
    return (
        lambda: check_domain_coverage(broken, plan.domain),
        expected,
        1.0,
        "zero or negative area",
    )


def _break_domain_gap():
    options, plan = _make_plan(())
    grid = voronoi(options, plan)
    dropped_xy = tuple(grid.centres[0])
    broken = Grid(
        vertices=grid.vertices,
        cells=grid.cells[1:],
        centres=grid.centres[1:],
        engine="voronoi",
    )
    return lambda: check_domain_coverage(broken, plan.domain), dropped_xy, SIZE, "cells cover"


def _break_domain_overlap():
    options, plan = _make_plan(())
    grid = voronoi(options, plan)
    # Duplicate cell 0 using fresh vertices so the edge table stays valid while area sums exceed domain.
    row0 = grid.cells[0]
    used = row0[row0 >= 0]
    offset = len(grid.vertices)
    vertices = np.vstack([grid.vertices, grid.vertices[used]])
    dup_row = np.full(grid.cells.shape[1], -1, dtype=grid.cells.dtype)
    dup_row[: len(used)] = np.arange(offset, offset + len(used), dtype=grid.cells.dtype)
    cells = np.vstack([grid.cells, dup_row[None, :]])
    centres = np.vstack([grid.centres, grid.centres[0:1]])
    broken = Grid(vertices=vertices, cells=cells, centres=centres, engine="voronoi")
    expected = tuple(grid.centres[0])
    return lambda: check_domain_coverage(broken, plan.domain), expected, SIZE, "cells cover"


def _break_stream_chain():
    river = LineFamily("rivers", "cell", (_line((0, 80), (120, 80), (W, 80)),))
    options, plan = _make_plan((river,))
    grid = voronoi(options, plan)
    chain = grid.chains[0]
    # Skip an intermediate cell so consecutive chain cells share no face.
    broken_cells = np.delete(chain.cells, 1)
    broken_chain = Chain(family=chain.family, chain_id=chain.chain_id, cells=broken_cells)
    broken = replace(grid, chains=(broken_chain,))
    mid = 0.5 * (grid.centres[broken_cells[0]] + grid.centres[broken_cells[1]])
    return lambda: check_stream_chains(broken), tuple(mid), 1.0, "share no face"


def _break_missing_geology_faces():
    geo = LineFamily("geology", "face", (_line((120, 0), (120, H)),), ("west",), ("east",))
    options, plan = _make_plan((geo,))
    grid = voronoi(options, plan)
    broken = replace(grid, faces=None)
    return (
        lambda: check_imposed_faces(broken, {"geology": geo.lines}),
        _pt(120, H / 2),
        1.0,
        "no mesh faces",
    )


def _break_barrier_face_gap():
    wall = LineFamily("barriers", "face", (_line((60, 80), (180, 80)),))
    options, plan = _make_plan((wall,))
    grid = voronoi(options, plan)
    assert grid.faces is not None
    rows = np.flatnonzero(grid.faces.family == grid.faces.names.index("barriers"))
    drop = int(rows[len(rows) // 2])
    mid = 0.5 * (grid.vertices[grid.faces.node_a[drop]] + grid.vertices[grid.faces.node_b[drop]])
    broken = replace(grid, faces=_drop_face_row(grid.faces, drop))
    return (
        lambda: check_imposed_faces(broken, {"barriers": wall.lines}),
        tuple(mid),
        SIZE,
        "face gap",
    )


def _break_shifted_geology_face():
    geo = LineFamily("geology", "face", (_line((120, 0), (120, H)),), ("west",), ("east",))
    options, plan = _make_plan((geo,))
    grid = voronoi(options, plan)
    assert grid.faces is not None
    rows = np.flatnonzero(grid.faces.family == grid.faces.names.index("geology"))
    node = int(grid.faces.node_a[rows[len(rows) // 2]])
    vertices = grid.vertices.copy()
    vertices[node, 0] += 0.5
    broken = Grid(
        vertices=vertices,
        cells=grid.cells,
        centres=grid.centres,
        engine="voronoi",
        faces=grid.faces,
        chains=grid.chains,
    )
    return (
        lambda: check_imposed_faces(broken, {"geology": geo.lines}),
        tuple(vertices[node]),
        SIZE,
        "face gap",
    )


BROKEN_CASES = [
    ("zero_area_cell", _break_zero_area_cell),
    ("domain_gap", _break_domain_gap),
    ("domain_overlap", _break_domain_overlap),
    ("broken_stream_chain", _break_stream_chain),
    ("missing_geology_faces", _break_missing_geology_faces),
    ("barrier_face_gap", _break_barrier_face_gap),
    ("shifted_geology_face", _break_shifted_geology_face),
]


@pytest.mark.parametrize(("name", "builder"), BROKEN_CASES, ids=[row[0] for row in BROKEN_CASES])
def test_each_broken_mesh_is_refused_with_location(name: str, builder) -> None:
    check_fn, expected_xy, tol_m, match = builder()
    with pytest.raises(MeshError, match=match) as caught:
        check_fn()
    _assert_one_line_e301(caught.value, expected_xy, tol_m)


# -- open lake shore emits UserWarning with project-CRS location ------------------------


def test_open_lake_shore_hand_broken_warns_with_location() -> None:
    lake = LineFamily("lakes", "face", (_ring(120, 80, 45),), closed=True)
    options, plan = _make_plan((lake,))
    grid = voronoi(options, plan)
    assert grid.faces is not None
    rows = np.flatnonzero(grid.faces.family == grid.faces.names.index("lakes"))
    drop = int(rows[0])
    mid = 0.5 * (grid.vertices[grid.faces.node_a[drop]] + grid.vertices[grid.faces.node_b[drop]])
    broken = replace(grid, faces=_drop_face_row(grid.faces, drop))
    resampled = resample_families(
        plan.lines, domain=plan.domain, size_field=plan.size_field
    ).families
    lake_lines = next(fam.lines for fam in resampled if fam.name == "lakes")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        check_imposed_faces(broken, {"lakes": lake_lines})
    user_warnings = [w for w in caught if issubclass(w.category, UserWarning)]
    assert len(user_warnings) == 1
    message = str(user_warnings[0].message)
    assert "shore left open" in message
    x, y = _extract_xy(message)
    assert np.hypot(x - mid[0], y - mid[1]) <= SIZE


def test_pinched_lake_shore_builds_and_warns_with_location() -> None:
    # A lake with an 8 m narrow neck while cell_size is 25 m leaves part of the shore open.
    lake_line = _line(
        (100, 100),
        (140, 100),
        (140, 120),
        (150, 120),
        (150, 100),
        (190, 100),
        (190, 160),
        (150, 160),
        (150, 128),
        (140, 128),
        (140, 160),
        (100, 160),
        (100, 100),
    )
    options, plan = _make_plan(
        (LineFamily("lakes", "face", (lake_line,), closed=True),),
        w=300.0,
        h=260.0,
        size=25.0,
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        grid = voronoi(options, plan)
    user_warnings = [w for w in caught if issubclass(w.category, UserWarning)]
    assert len(user_warnings) == 1
    message = str(user_warnings[0].message)
    assert "shore left open" in message
    x, y = _extract_xy(message)
    # Gap lies near the pinched neck around (X0 + 145, Y0 + 124).
    assert np.hypot(x - (X0 + 145.0), y - (Y0 + 124.0)) <= 40.0
    check_domain_coverage(grid, plan.domain)


# -- table 3: free end of a stream inside the domain (1, 2, 3 streams) ------------------


def _wavy_domain() -> Polygon:
    t = np.linspace(0.0, 2.0 * np.pi, 48, endpoint=False)
    r = 1.0 - 0.10 * np.sin(3.0 * t + 0.4)
    return Polygon(
        np.column_stack([X0 + 200.0 + 170.0 * r * np.cos(t), Y0 + 150.0 + 120.0 * r * np.sin(t)])
    )


FREE_END_CASES = [
    (
        "one_stream_both_ends_free",
        None,
        (_line((60, 80), (120, 90), (180, 75)),),
        (),
    ),
    (
        "one_stream_head_inside_outlet_past_boundary",
        None,
        (_line((120, 120), (120, 40), (120, -25)),),
        (),
    ),
    (
        "one_stream_head_near_wavy_boundary",
        _wavy_domain(),
        (_line((200, 180), (200, 46)),),
        (),
    ),
    (
        "two_streams_y_confluence_free_heads",
        None,
        (
            _line((50, 120), (130, 80), (200, 80)),
            _line((55, 40), (130, 80)),
        ),
        (),
    ),
    (
        "two_streams_close_free_heads",
        None,
        (
            _line((70, 85), (180, 120)),
            _line((70, 75), (180, 40)),
        ),
        (),
    ),
    (
        "three_streams_all_ends_free_with_constraints",
        None,
        (
            _line((45, 130), (120, 80), (205, 70)),
            _line((50, 35), (120, 80)),
            _line((150, 135), (165, 75)),
        ),
        (
            LineFamily("geology", "face", (_line((100, 0), (100, H)),), ("west",), ("east",)),
            LineFamily("barriers", "face", (_line((195, 115), (225, 135)),)),
        ),
    ),
    (
        "three_streams_wavy_outlet_past_boundary",
        _wavy_domain(),
        (
            _line((120, 210), (200, 140), (200, 10)),
            _line((280, 200), (200, 140)),
            _line((270, 100), (200, 95)),
        ),
        (LineFamily("lakes", "face", (_ring(200, 215, 28),), closed=True),),
    ),
    (
        "stream_double_crossing_geology",
        None,
        (_line((20, 110), (110, 110), (140, 80), (105, 50), (220, 50)),),
        (LineFamily("geology", "face", (_line((120, 0), (120, H)),), ("west",), ("east",)),),
    ),
]


@pytest.mark.parametrize(
    ("name", "domain", "rivers", "extra_families"),
    FREE_END_CASES,
    ids=[row[0] for row in FREE_END_CASES],
)
def test_free_end_streams_build_valid_continuous_meshes(
    name: str,
    domain: Polygon | None,
    rivers: tuple[LineString, ...],
    extra_families: tuple[LineFamily, ...],
) -> None:
    import shapely

    families = (LineFamily("rivers", "cell", rivers), *extra_families)
    w = 400.0 if domain is not None else W
    h = 300.0 if domain is not None else H
    options, plan = _make_plan(families, domain=domain, w=w, h=h)
    grid = voronoi(options, plan)
    check_domain_coverage(grid, plan.domain)
    check_stream_chains(grid)
    assert len(grid.chains) == len(rivers)
    # Every generator lies inside the domain (up to boundary rounding).
    assert shapely.contains_xy(
        plan.domain.buffer(1.0e-6), grid.centres[:, 0], grid.centres[:, 1]
    ).all()
    for chain in grid.chains:
        ids = chain.cells
        step = ids[:-1] != ids[1:]
        assert (edge_between(grid, ids[:-1][step], ids[1:][step]) >= 0).all()


# -- table 4: the clip to the domain keeps a tolerated line whole, and reports the rest ---


def _boundary_tol(domain) -> float:
    xmin, ymin, xmax, ymax = domain.bounds
    return VoronoiNumbers().outline * max(xmax - xmin, ymax - ymin)


def test_line_within_tolerance_outside_is_kept_whole_and_uncut() -> None:
    dom = _box_domain()
    tol = _boundary_tol(dom)
    river = LineFamily("rivers", "cell", (_line((0, -1e-7), (120, -1e-7), (W, -1e-7)),))
    out = clip_families_to_domain((river,), dom, tol)
    assert len(out) == 1 and len(out[0].lines) == 1
    assert out[0].lines[0].equals(river.lines[0])
    zigzag = LineFamily(
        "rivers", "cell", (_line((0, 0), (40, -1e-9), (80, 1e-9), (120, -1e-9), (W, 0)),)
    )
    out = clip_families_to_domain((zigzag,), dom, tol)
    assert len(out[0].lines) == 1
    assert out[0].lines[0].equals(zigzag.lines[0])


def test_stream_within_tolerance_outside_builds_one_whole_chain() -> None:
    river = LineFamily("rivers", "cell", (_line((0, -1e-7), (120, -1e-7), (W, -1e-7)),))
    options, plan = _make_plan((river,))
    grid = voronoi(options, plan)
    assert len(grid.chains) == 1
    assert len(grid.chains[0].cells) >= 3


def test_family_fully_outside_domain_is_refused_with_crs_hint() -> None:
    river = LineFamily("rivers", "cell", (_line((0, -5.0), (W, -5.0)),))
    options, plan = _make_plan((river,))
    with pytest.raises(MeshError, match="check the CRS and the outline") as caught:
        voronoi(options, plan)
    _assert_one_line_e301(caught.value, _pt(0.5 * W, -5.0), 1.0)


def test_family_fully_outside_domain_is_refused_at_the_clip() -> None:
    dom = _box_domain()
    river = LineFamily("rivers", "cell", (_line((0, -5.0), (W, -5.0)),))
    with pytest.raises(MeshError, match="check the CRS and the outline") as caught:
        clip_families_to_domain((river,), dom, _boundary_tol(dom))
    _assert_one_line_e301(caught.value, _pt(0.5 * W, -5.0), 1.0)


def test_largely_cut_line_warns_with_share_and_first_place() -> None:
    river = LineFamily("rivers", "cell", (_line((-60, 80), (120, 80), (W + 60, 80)),))
    options, plan = _make_plan((river,))
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        grid = voronoi(options, plan)
    user = [w for w in caught if issubclass(w.category, UserWarning)]
    assert len(user) == 1
    message = str(user[0].message)
    assert "33.33%" in message and "cut" in message
    x, y = _extract_xy(message)
    assert np.hypot(x - _pt(0.0, 80.0)[0], y - _pt(0.0, 80.0)[1]) <= 1.0
    assert len(grid.chains) == 1


# -- table 5: the build checks every imposed face line through one function ---------------


def test_build_calls_the_one_imposed_face_check(monkeypatch) -> None:
    import hydromodpy.mesh.voronoi as voronoi_module

    wall = LineFamily("barriers", "face", (_line((80, 40), (160, 120)),))
    river = LineFamily("rivers", "cell", (_line((0, 80), (120, 90), (W, 80)),))
    options, plan = _make_plan((river, wall))
    calls = []
    real = voronoi_module.check_imposed_faces

    def spy(grid, lines, **kwargs):
        calls.append(sorted(name for name, line_list in lines.items() if line_list))
        return real(grid, lines, **kwargs)

    monkeypatch.setattr(voronoi_module, "check_imposed_faces", spy)
    voronoi(options, plan)
    assert calls == [["barriers"]]


def _plan_constraints(plan: MeshPlan):
    """The constraint plan and the resampled lines of `plan`, built as the engine builds them."""
    clipped = clip_families_to_domain(plan.lines, plan.domain, _boundary_tol(plan.domain))
    lines = resample_families(clipped, domain=plan.domain, size_field=plan.size_field).families
    frame = local_frame(plan.domain)
    h = SizeSampler(plan.size_field, frame)
    zones = tuple(sorted({z for fam in lines for z in (*fam.zone_left, *fam.zone_right)}))
    return place_constraints(plan.domain, lines, zones, 10.0, frame, h), frame, lines


def test_crossed_barrier_face_gap_is_refused_at_the_crossing() -> None:
    wall = LineFamily("barriers", "face", (_line((80, 40), (160, 120)),))
    river = LineFamily("rivers", "cell", (_line((0, 80), (120, 90), (W, 80)),))
    options, plan = _make_plan((river, wall))
    grid = voronoi(options, plan)
    constraints, frame, resampled = _plan_constraints(plan)
    imposed = imposed_face_lines(constraints)
    assert "barriers" in imposed and imposed["barriers"]
    face_lines = {
        fam.name: tuple(frame.to_local(ln) for ln in fam.lines)
        for fam in resampled
        if fam.intent == "face"
    }
    local = Grid(
        vertices=frame.to_local(grid.vertices),
        cells=grid.cells,
        centres=frame.to_local(grid.centres),
        engine="voronoi",
        faces=grid.faces,
        cell_zone=grid.cell_zone,
    )
    rows = np.flatnonzero(grid.faces.family == grid.faces.names.index("barriers"))
    mid = 0.5 * (grid.vertices[grid.faces.node_a[rows]] + grid.vertices[grid.faces.node_b[rows]])
    crossing = np.array([129.2, 89.2])  # where the river crosses the wall, local frame
    drop = int(rows[np.argmin(np.hypot(*(mid - frame.to_world(crossing)).T))])
    broken = replace(local, faces=_drop_face_row(local.faces, drop))
    with pytest.raises(MeshError, match="face gap") as caught:
        check_imposed_faces(broken, face_lines, committed=imposed)
    assert caught.value.code == "E301"
    x, y = _extract_xy(str(caught.value))
    assert np.hypot(x - crossing[0], y - crossing[1]) <= SIZE


# -- table 6: cell validity, chain coverage, cell ids --------------------------------------


def _break_bowtie_cells():
    options, plan = _make_plan(())
    grid = voronoi(options, plan)
    vertices = np.asarray(grid.vertices, dtype=float).copy()
    on_box = (
        np.isclose(vertices[:, 0], X0)
        | np.isclose(vertices[:, 0], X0 + W)
        | np.isclose(vertices[:, 1], Y0)
        | np.isclose(vertices[:, 1], Y0 + H)
    )
    count = np.bincount(grid.cells[grid.cells >= 0], minlength=len(vertices))
    interior = np.flatnonzero((count >= 3) & ~on_box)
    k = int(interior[len(interior) // 2])
    moved = float(vertices[k, 0]) + 25.0
    vertices[k, 0] = moved
    broken = Grid(vertices=vertices, cells=grid.cells, centres=grid.centres, engine="voronoi")
    return lambda: check_domain_coverage(broken, plan.domain), (moved, float(vertices[k, 1]))


def test_non_convex_cell_is_refused() -> None:
    check_fn, near = _break_bowtie_cells()
    with pytest.raises(MeshError, match="not valid polygons") as caught:
        check_fn()
    _assert_one_line_e301(caught.value, near, 2.0 * SIZE)


def _river_layout():
    river = LineFamily("rivers", "cell", (_line((0, 80), (120, 90), (W, 80)),))
    options, plan = _make_plan((river,))
    return river, voronoi(options, plan)


def test_truncated_chain_is_refused_with_its_gap() -> None:
    river, grid = _river_layout()
    chain = grid.chains[0]
    broken_chain = Chain(family=chain.family, chain_id=chain.chain_id, cells=chain.cells[:-4])
    broken = replace(grid, chains=(broken_chain,))
    with pytest.raises(MeshError, match="covers only") as caught:
        check_stream_chains(broken, lines={"rivers": river.lines})
    assert caught.value.code == "E301"
    x, y = _extract_xy(str(caught.value))
    assert X0 <= x <= X0 + W and Y0 <= y <= Y0 + H


def test_wrong_cell_number_is_a_refusal_not_an_index_error() -> None:
    river, grid = _river_layout()
    chain = grid.chains[0]
    bad_cells = np.concatenate([chain.cells[:3], [grid.n_cells + 5]])
    broken_chain = Chain(family=chain.family, chain_id=chain.chain_id, cells=bad_cells)
    broken = replace(grid, chains=(broken_chain,))
    with pytest.raises(MeshError, match="outside 0\\.\\.") as caught:
        check_stream_chains(broken, lines={"rivers": river.lines})
    assert caught.value.code == "E301"
