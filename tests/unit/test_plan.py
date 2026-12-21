"""The mesh planner against the v2: line families, cleanup, smoothing, resampling, plans.

`EXPECTED` holds what the v2 planner (74654eb1d) returned on each input of this file, each
scenario computed once with the v2 Python. Coordinates are compared exactly. The size
fields are compared by the sha256 of their float64 bytes. The `oracle` rows are the planner
inputs of the two oracle projects `lake_island/a6_lake_and_wall` and
`island_boussinesq/boussinesq`, rebuilt from their v2 run.
"""

from __future__ import annotations

import hashlib
import json

import numpy as np
import pytest
from shapely.geometry import LineString, Point, Polygon, box

from hydromodpy.mesh import linework as W
from hydromodpy.mesh import plan as P
from hydromodpy.mesh.options import MeshOptions
from hydromodpy.mesh.plan import (
    Cleanup,
    GeologyLines,
    LineFamily,
    MeshInputs,
    RasterGrid,
    SizeField,
    Triangulation,
)

EXPECTED = json.loads(
    r"""{"positions":[{"name":"const_100","inner":[[10.0,0.0],[20.0,0.0],[30.0,0.0],[40.0,0.0],[50.0,0.0],[60.0,0.0],[70.0,0.0],[80.0,0.0],[90.0,0.0]],"positions":[10.0,20.0,30.0,40.0,50.0,60.0,70.0,80.0,90.0],"short":0},{"name":"ramp_100","inner":[[10.412394810071786,0.0],[21.90533119142737,0.0],[34.59232837448024,0.0],[48.603690458756084,0.0],[64.07073865415045,0.0],[81.14852011505849,0.0]],"positions":[10.412394810071786,21.90533119142737,34.59232837448024,48.603690458756084,64.07073865415045,81.14852011505849],"short":0},{"name":"ring_short","inner":[[6.666666666666666,0.0],[13.333333333333332,0.0]],"positions":[6.666666666666666,13.333333333333332],"short":1},{"name":"short_7","inner":[],"positions":[],"short":1},{"name":"diag_ramp","inner":[[6.031240982742871,8.04165464365716],[12.427844033339824,16.570458711119763],[19.20778176858435,25.610375691445803],[26.397876586103944,35.19716878147192],[34.020629001374914,45.36083866849989],[42.10213783311515,56.13618377748686],[50.673260550876726,67.56434740116897],[59.760186020176974,79.68024802690263],[75.96592269809466,80.0],[94.00607706940718,80.0],[113.89602544047187,80.0],[135.82490889327596,80.0]],"positions":[10.052068304571451,20.713073388899705,32.01296961430725,43.996460976839906,56.70104833562486,70.17022972185858,84.45543425146121,99.60031003362829,115.96592269809466,134.00607706940718,153.89602544047187,175.82490889327596],"short":0}],"smooth":{"stair":{"ext":[[0.0,0.0],[45.0,0.0],[50.0,5.0],[5.0,50.0],[0.0,0.0]],"holes":[]},"stair_pinned":{"ext":[[0.0,0.0],[45.0,0.0],[50.0,5.0],[40.0,20.0],[5.0,50.0],[0.0,0.0]],"holes":[]},"stair_line":{"ext":[[0.0,0.0],[45.0,0.0],[50.0,5.0],[30.0,30.0],[5.0,50.0],[0.0,0.0]],"holes":[]},"rect":"same"},"clean":{"merged":3,"cut":0,"snapped":3,"dropped":1,"domain":{"ext":[[0.0,0.0],[1000.0,0.0],[1000.0,1000.0],[0.0,1000.0],[0.0,0.0]],"holes":[[[600.0,600.0],[700.0,600.0],[700.0,700.0],[600.0,700.0],[600.0,600.0]]]},"lake":{"ext":[[100.0,700.0],[300.0,700.0],[300.0,900.0],[100.0,900.0],[100.0,700.0]],"holes":[]},"rivers":[[[500.0,0.0],[500.0,300.0],[500.0,500.0]],[[100.0,100.0],[400.0,100.0]],[[200.0,300.0],[200.0,700.0]]],"barriers":[[[700.0,0.0],[700.0,400.0]]],"contacts":[[[900.0,0.0],[900.0,1000.0]]]},"stub":{"cut":1,"snapped":1,"merged":0,"rivers":[[[0.0,400.0],[100.0,400.5],[400.0,400.5],[400.0,800.0]],[[0.0,400.2],[900.0,400.2]],[[0.0,600.0],[100.0,600.0],[300.0,600.5]],[[300.0,600.5],[900.0,600.5]]]},"contacts":{"exact":{"lines":[[[500.0,0.0],[500.0,500.0]],[[500.0,500.0],[500.0,1000.0]],[[1000.0,500.0],[500.0,500.0]]],"left":["a","a","b"],"right":["b","c","c"]},"grid":{"lines":[[[500.0,0.0],[500.0,500.0]],[[500.0,500.0],[500.0,1000.0]],[[1000.0,500.0],[500.0,500.0]]],"left":["a","a","b"],"right":["b","c","c"]}},"families":{"triangle":{"families":[{"name":"rivers","intent":"cell","closed":false,"lines":[[[0.0,400.0],[300.0,400.0],[500.0,400.0],[1000.0,400.0]]],"left":[],"right":[]},{"name":"geology","intent":"face","closed":false,"lines":[[[700.0,0.0],[700.0,1000.0]]],"left":["a"],"right":["b"]},{"name":"lakes","intent":"face","closed":true,"lines":[[[300.0,300.0],[300.0,500.0],[500.0,500.0],[500.0,300.0],[300.0,300.0]]],"left":[],"right":[]},{"name":"barriers","intent":"face","closed":false,"lines":[[[300.0,500.0],[400.0,500.0],[600.0,700.0]]],"left":[],"right":[]}],"notes":[]},"catchment":{"families":[],"notes":["[mesh.families] rivers = 'cell' is skipped: the mesh engine 'catchment' ignores the rivers.","[mesh.families] geology = 'face' is skipped: the mesh engine 'catchment' ignores the geology.","[mesh.families] lakes = 'face' is skipped: the mesh engine 'catchment' ignores the lakes.","[mesh.families] barriers = 'face' is skipped: the mesh engine 'catchment' ignores the barriers."]},"voronoi":{"families":[{"name":"rivers","intent":"cell","closed":false,"lines":[[[0.0,400.0],[295.0,400.0]],[[505.0,400.0],[1000.0,400.0]]],"left":[],"right":[]},{"name":"geology","intent":"face","closed":false,"lines":[[[700.0,0.0],[700.0,1000.0]]],"left":["a"],"right":["b"]},{"name":"lakes","intent":"face","closed":true,"lines":[[[300.0,300.0],[300.0,500.0],[500.0,500.0],[500.0,300.0],[300.0,300.0]]],"left":[],"right":[]},{"name":"barriers","intent":"face","closed":false,"lines":[[[300.0,500.0],[400.0,500.0],[600.0,700.0]]],"left":[],"right":[]}],"notes":[]},"triangle_ws":{"families":[{"name":"geology","intent":"face","closed":false,"lines":[[[700.0,0.0],[700.0,1000.0]]],"left":["a"],"right":["b"]},{"name":"lakes","intent":"face","closed":true,"lines":[[[300.0,300.0],[300.0,500.0],[500.0,500.0],[500.0,300.0],[300.0,300.0]]],"left":[],"right":[]},{"name":"barriers","intent":"face","closed":false,"lines":[[[300.0,500.0],[400.0,500.0],[600.0,700.0]]],"left":[],"right":[]},{"name":"watershed_boundary","intent":"face","closed":true,"lines":[[[100.0,100.0],[100.0,900.0],[900.0,900.0],[900.0,100.0],[100.0,100.0]]],"left":[],"right":[]}],"notes":[]}},"resample":{"short":0,"fixed":[[360.0,300.0],[260.0,300.0]],"families":[{"name":"lakes","lines":[[[360.0,300.0],[360.0,268.0713600905624],[336.47382987625133,260.0],[305.9876933337759,260.0],[276.6143358422148,260.0],[260.0,271.78399263817147],[260.0,300.0],[291.9734118870539,300.0],[325.28493184076433,300.0],[360.0,300.0]]]},{"name":"rivers","lines":[[[0.0,100.0],[20.178697558911907,100.0],[41.06720022782909,100.0],[62.79549420040606,100.0],[85.39005145116799,100.0],[108.89767336248494,100.0],[133.34564454441775,100.0],[158.77600158461743,100.0],[185.2275515263815,100.0],[212.73707393698362,100.0],[241.35885610699017,100.0],[271.1267138300515,100.0],[301.5223965860591,101.42724679943039],[324.87395623176457,123.31933396727928],[348.91006253855926,145.8531836298993],[373.6437179699717,169.04098559684846],[399.09820075044837,192.90456320354537],[425.29545209110927,217.46448633541496],[452.2561881794615,242.74017641824517],[480.0,268.75],[506.5341884855218,293.6258017051766],[533.7861590348272,319.1745240951505],[561.7748924894569,345.4139617088658],[590.5210027994666,372.36344012449996],[620.0,400.0]]]},{"name":"barriers","lines":[[[420.0,300.0],[389.49551167217606,300.0],[360.0,300.0],[325.28493184076433,300.0],[291.9734118870539,300.0],[260.0,300.0]],[[480.0,200.0],[480.0,234.375],[480.0,268.75],[480.0,306.5625],[480.0,344.375],[480.0,382.1875],[480.0,420.0]]]}]},"size_values_sample":[24.0,32.02],"smooth_catchment":{"plain":{"domain":{"ext":[[100.0,100.0],[600.0,105.0],[550.0,155.0],[550.0,600.0],[100.0,600.0],[100.0,100.0]],"holes":[]},"watershed":{"ext":[[100.0,100.0],[600.0,105.0],[550.0,155.0],[550.0,600.0],[100.0,600.0],[100.0,100.0]],"holes":[]},"unsmoothed":[]},"river_outlet":{"domain":{"ext":[[100.0,100.0],[595.0,100.0],[600.0,105.0],[580.0,130.0],[560.0,150.0],[550.0,155.0],[550.0,600.0],[100.0,600.0],[100.0,100.0]],"holes":[]},"watershed":{"ext":[[100.0,100.0],[595.0,100.0],[600.0,105.0],[580.0,130.0],[560.0,150.0],[550.0,155.0],[550.0,600.0],[100.0,600.0],[100.0,100.0]],"holes":[]},"unsmoothed":[]},"ws_face_buffer":{"domain":{"ext":[[70.0,70.0],[70.0,630.0],[580.0,630.0],[580.0,185.0],[630.0,135.0],[630.0,70.0],[70.0,70.0]],"holes":[]},"watershed":{"ext":[[100.0,100.0],[600.0,105.0],[550.0,155.0],[550.0,600.0],[100.0,600.0],[100.0,100.0]],"holes":[]},"unsmoothed":[]}},"plans":{"triangle_river":{"nominal":60.0,"domain":{"ext":[[620.0,0.0],[620.0,620.0],[0.0,620.0],[0.0,0.0],[620.0,0.0]],"holes":[]},"notes":["gaps: the cell size follows 32 gaps between face lines or the domain outline, 2 cells across, down to 20.0 m","1 line edges between fixed nodes are shorter than 0.8 local cell and were kept whole"],"sizes":{"pixel":20.0,"cell_size":60.0,"river_cell_size":30.0,"river_band":90.0},"lines":[{"name":"barriers","intent":"face","closed":false,"lines":[[[450.0,150.0],[450.0,197.358074434181],[450.0,226.87605332632023],[450.0,250.0],[434.30773115491996,262.55381507606404],[419.1291755489373,274.69665956085015],[400.0,290.0],[381.8634255041655,304.5092595966676],[367.4400095768508,316.04799233851935],[350.0,330.0]],[[100.0,400.0],[148.26484019458144,400.0],[200.0,400.0],[225.28910519786643,450.57821039573287],[250.0,500.0]]]},{"name":"lakes","intent":"face","closed":true,"lines":[[[300.0,250.0],[300.0,283.8840155945419],[300.0,317.7680311890838],[320.0,330.0],[350.0,330.0],[372.69820879603486,330.0],[391.7405918889295,330.0],[400.0,315.4435857017379],[400.0,290.0],[400.0,262.96580679641374],[386.03334947367784,250.0],[347.54811602605434,250.0],[311.57894736842104,250.0],[300.0,250.0]]]},{"name":"rivers","intent":"cell","closed":false,"lines":[[[0.0,120.0],[31.13104798071213,122.07540319871414],[63.58058353588334,124.2387055690589],[95.31413091343738,126.35427539422916],[126.34685913139111,128.42312394209273],[156.735974807903,130.44906498719354],[187.38586888251814,132.49239125883454],[218.7301058648461,134.5820070576564],[250.78178500489045,136.7187856669927],[283.55764112999464,138.90384274199965],[301.7127735966678,156.2713491683436],[305.108004567598,188.52604339218107],[308.3864157488721,219.67094961428478],[311.57894736842104,250.0],[314.3382255687304,276.2131429029389],[317.18025335820795,303.2124069029758],[320.0,330.0],[320.0,361.2670700389999],[320.0,393.608686284125],[320.0,425.95030252925005],[320.0,458.2919187743751],[320.0,490.6335350195001],[320.0,522.9751512646251],[320.0,555.31676750975],[320.0,587.658383754875],[320.0,620.0]]]}],"size":"b8100828383cc3f87d92ede78023ce87118ff03089aacce94456387241fbb5e7","catchment":null},"voronoi_lake":{"nominal":50.0,"domain":{"ext":[[620.0,0.0],[620.0,620.0],[0.0,620.0],[0.0,0.0],[620.0,0.0]],"holes":[]},"notes":["gaps: the cell size follows 8 gaps between face lines or the domain outline, 2 cells across, down to 20.0 m","lakes: the faces follow lake 0 smoothed at 28.6 m, the cell scale: 3494 m2 of arms narrower than 57 m left out, 0 m2 of land as narrow taken in; a cell the lake covers for most of its area stays a lake cell","1 line edges between fixed nodes are shorter than 0.8 local cell and were kept whole"],"sizes":{"pixel":20.0,"cell_size":50.0,"river_cell_size":20.0,"river_band":100.0},"lines":[{"name":"barriers","intent":"face","closed":false,"lines":[[[450.0,150.0],[450.0,200.0],[450.0,250.0],[420.53270916838886,273.57383266528893],[400.0,290.0],[385.05361643153526,301.9571068547718],[370.9599102376102,313.2320718099119],[355.2319754831147,325.8144196135083],[350.0,330.0]],[[100.0,400.0],[150.0,400.0],[200.0,400.0],[225.6542563770117,451.3085127540234],[250.0,500.0]]]},{"name":"lakes","intent":"face","closed":true,"lines":[[[327.3956743724708,289.93578413051046],[355.2319754831147,325.8144196135083],[377.8818713961869,328.0229402839649],[394.6250985256484,314.8840991020826],[400.0,290.0],[393.43170917878183,263.32986752429343],[362.60822351854534,250.00000000000003],[336.7762689439081,263.37777759855345],[327.3956743724708,289.93578413051046]]]},{"name":"rivers","intent":"cell","closed":false,"lines":[[[0.0,120.0],[20.139296493354284,121.34261976622362],[42.0066570493194,122.80044380328796],[63.7402251373891,124.24934834249261],[85.04502568336434,125.66966837889096],[105.93176219149224,127.06211747943281],[126.40975737006482,128.4273171580043],[146.4862450920904,129.76574967280604],[166.44576775054034,131.0963845167027],[186.7802146001889,132.45201430667927],[207.52037729338835,133.83469181955923],[228.67928432096943,135.24528562139795],[250.25987116830237,136.68399141122015],[272.27001760482267,138.15133450698818],[294.6179639941358,139.64119759960906],[301.74422367997016,156.57012495971674],[304.04344526727334,178.41273003909703],[306.2725966565345,199.58966823707806],[308.43342120312565,220.1175014296935],[310.5320995232406,240.05494547078592]],[[320.0,340.0],[320.0,363.7288945620158],[320.0,387.0262677836507],[320.0,410.32364100528565],[320.0,433.6210142269206],[320.0,456.9183874485555],[320.0,480.21576067019043],[320.0,503.51313389182536],[320.0,526.8105071134603],[320.0,550.1078803350952],[320.0,573.4052535567301],[320.0,596.702626778365],[320.0,620.0]]]}],"size":"7bb31de32963a8bf9fac5223bf9b2208bd0dca2dad46017170f0a2cf0ebd0532","catchment":null},"regular":{"nominal":20.0,"domain":{"ext":[[620.0,0.0],[620.0,620.0],[0.0,620.0],[0.0,0.0],[620.0,0.0]],"holes":[]},"notes":[],"sizes":{"pixel":20.0,"cell_size":20.0},"lines":[{"name":"barriers","intent":"face","closed":false,"lines":[[[450.0,150.0],[450.0,250.0],[400.0,290.0],[350.0,330.0]],[[100.0,400.0],[200.0,400.0],[250.0,500.0]]]},{"name":"lakes","intent":"face","closed":true,"lines":[[[300.0,250.0],[300.0,330.0],[400.0,330.0],[400.0,250.0],[300.0,250.0]]]},{"name":"rivers","intent":"cell","closed":false,"lines":[[[0.0,120.0],[150.0,130.0],[300.0,140.0],[320.0,330.0],[320.0,620.0]]]}],"size":null,"catchment":null},"catchment":{"nominal":20.0,"domain":{"ext":[[620.0,0.0],[620.0,620.0],[0.0,620.0],[0.0,0.0],[620.0,0.0]],"holes":[]},"notes":["[mesh.families] rivers = 'cell' is skipped: the mesh engine 'catchment' ignores the rivers.","[mesh.families] geology = 'face' is skipped: the mesh engine 'catchment' ignores the geology.","[mesh.families] lakes = 'face' is skipped: the mesh engine 'catchment' ignores the lakes.","[mesh.families] barriers = 'face' is skipped: the mesh engine 'catchment' ignores the barriers."],"sizes":{"pixel":20.0,"cell_size":20.0},"lines":[],"size":null,"catchment":{"ext":[[40.0,40.0],[580.0,40.0],[580.0,580.0],[40.0,580.0],[40.0,40.0]],"holes":[]}}},"oracle":{"lake_island":{"nominal":60.0,"notes":["gaps: the cell size follows 41 gaps between face lines or the domain outline, 2 cells across, down to 19.7 m","1 line edges between fixed nodes are shorter than 0.8 local cell and were kept whole"],"size":"6a64c6b6ef396c882fccbf9635043f5d6793fdf248af0dea76d2fef0b41fc1c3","lines":[{"name":"barriers","closed":false,"lines":[[[420.0,300.0],[400.0,300.0],[380.0,300.0],[360.0,300.0],[340.0,300.0],[320.0,300.0],[300.0,300.0],[280.0,300.0],[260.0,300.0],[250.0,300.0]],[[480.0,200.0],[480.0,219.9253850005761],[480.0,239.85077000115223],[480.0,259.7761550017284],[480.0,279.7015400023045],[480.0,299.6269250028806],[480.0,319.55231000345674],[480.0,339.47769500403285],[480.0,359.403080004609],[480.0,379.3284650051851],[480.0,399.2538500057612],[480.0,420.0]]]},{"name":"lakes","closed":true,"lines":[[[260.0,260.0],[260.0,280.0],[260.0,300.0],[280.0,300.0],[300.0,300.0],[320.0,300.0],[340.0,300.0],[360.0,300.0],[360.0,280.0],[360.0,260.0],[340.0,260.0],[320.0,260.0],[300.0,260.0],[280.0,260.0],[260.0,260.0]]]}],"sizes":{"pixel":19.677419354838708,"cell_size":60.0}},"island_boussinesq":{"nominal":30.0,"notes":[],"size":"344afcfb7a37f40c0837d037284b87d624ca189b24b794070da60afb8b472f1e","lines":[],"sizes":{"pixel":19.677419354838708,"cell_size":30.0}}}}"""
)

CRS = 'PROJCS["test",GEOGCS["test"]]'


def coords(geometry):
    """A polygon as its rings, a line as its vertices, as nested lists."""
    if geometry.geom_type == "Polygon":
        return {
            "ext": [list(c) for c in geometry.exterior.coords],
            "holes": [[list(c) for c in ring.coords] for ring in geometry.interiors],
        }
    return [list(c) for c in geometry.coords]


def grid(n, pixel):
    return RasterGrid(0.0, n * pixel, 0.0, n * pixel, pixel, pixel, n, n, CRS)


def inputs(g, **members):
    return MeshInputs(**{"domain": box(0, 0, g.xmax, g.ymax), "grid": g, **members})


def sha(values):
    return hashlib.sha256(np.ascontiguousarray(values).tobytes()).hexdigest()


def needs_sizing():
    return pytest.importorskip("hydromodpy.mesh.sizing")


# -- resampling at the local size -----------------------------------------------------------


def size_const(xy):
    return np.full(len(xy), 10.0)


def size_ramp(xy):
    return 10.0 + xy[:, 0] / 10.0


POSITIONS = [
    pytest.param([(0, 0), (100, 0)], size_const, False, id="const_100"),
    pytest.param([(0, 0), (100, 0)], size_ramp, False, id="ramp_100"),
    pytest.param([(0, 0), (20, 0)], size_const, True, id="ring_short"),
    pytest.param([(0, 0), (7, 0)], size_const, False, id="short_7"),
    pytest.param([(0, 0), (60, 80), (160, 80)], size_ramp, False, id="diag_ramp"),
]


@pytest.mark.parametrize(("line", "size_at", "ring"), POSITIONS)
def test_positions_at_the_local_size(request, line, size_at, ring):
    want = next(row for row in EXPECTED["positions"] if row["name"] == request.node.callspec.id)
    inner, positions, short = W.positions_at_local_size(LineString(line), 2.5, size_at, ring=ring)
    assert [list(map(float, p)) for p in inner] == want["inner"]
    assert [float(p) for p in positions] == want["positions"]
    assert int(short) == want["short"]


def test_the_size_field_is_sampled_bilinearly():
    sf = size_field_ramp()
    sampled = P.sample(sf, np.array([[100.0, 100.0], [300.5, 20.0]]))
    assert [float(v) for v in sampled] == EXPECTED["size_values_sample"]


def size_field_ramp():
    g = RasterGrid(0.0, 620.0, 0.0, 620.0, 20.0, 20.0, 31, 31, CRS)
    xs = (np.arange(31) + 0.5) * 20.0
    return SizeField(values=np.tile(20.0 + 0.04 * xs, (31, 1)), grid=g)


def test_barriers_split_on_a_lake_ring_and_welded_back():
    sf = size_field_ramp()
    lake = Polygon([(360, 300), (360, 260), (260, 260), (260, 300), (360, 300)])
    wall = LineString([(420, 300), (360, 300), (260, 300), (250, 300)])
    dam = LineString([(480, 200), (480, 420)])
    river = LineString([(0, 100), (300, 100), (620, 400)])
    families = [
        LineFamily("lakes", "face", (LineString(lake.exterior.coords),), closed=True),
        LineFamily("barriers", "face", (wall, dam)),
        LineFamily("rivers", "cell", (river,)),
    ]
    split = W.split_barriers(families, 1e-9 * 620, shortest=lambda p: 0.5 * P.sample(sf, p))
    resampled = W.resample_families(
        split.families, domain=box(0, 0, 620, 620), size_field=sf, fixed_points=split.fixed_points
    )
    welded = split.welded(resampled.families)
    want = EXPECTED["resample"]
    assert resampled.short_fixed_edges == want["short"]
    assert split.fixed_points.tolist() == want["fixed"]
    assert [(f.name, [coords(line) for line in f.lines]) for f in welded] == [
        (f["name"], f["lines"]) for f in want["families"]
    ]


# -- cleanup ---------------------------------------------------------------------------------


def dirty_inputs():
    domain = Polygon(
        [(0, 0), (0.3, 0), (1000, 0), (1000, 1000), (0, 1000)],
        [
            [(20, 20), (22, 20), (22, 22), (20, 22)],
            [(600, 600), (700, 600), (700, 700), (600, 700)],
        ],
    )
    lake = Polygon([(100, 700), (100.3, 700), (300, 700), (300, 900), (100, 900)])
    rivers = (
        LineString([(500, 0), (500, 300), (500, 500)]),
        LineString([(100, 100), (100.3, 100), (400, 100)]),
        LineString([(200, 300), (200, 699.5)]),
    )
    contact = GeologyLines((LineString([(900, 0.7), (900, 1000)]),), ("a",), ("b",))
    return inputs(
        grid(100, 10.0),
        domain=domain,
        lakes=(("lake", lake),),
        rivers=rivers,
        barriers=(("wall", LineString([(700, 0.5), (700, 400)])),),
        geology=contact,
    )


def test_a_dirty_input_is_cleaned_as_the_v2_does():
    cleanup = Cleanup(tolerance=1.0)
    dropped = W.drop_small_holes(dirty_inputs(), size_const, cleanup)
    cleaned = W.clean_lines(dropped, MeshOptions(), cleanup)
    got = {
        "merged": cleanup.merged_vertices,
        "cut": cleanup.cut_ends,
        "snapped": cleanup.snapped_ends,
        "dropped": cleanup.dropped_holes,
        "domain": coords(cleaned.domain),
        "lake": coords(cleaned.lakes[0][1]),
        "rivers": [coords(line) for line in cleaned.rivers],
        "barriers": [coords(line) for _, line in cleaned.barriers],
        "contacts": [coords(line) for line in cleaned.geology.lines],
    }
    assert got == EXPECTED["clean"]
    assert [name for name, _ in cleaned.lakes] == ["lake"]


def test_a_river_end_running_along_another_river_is_cut_then_snapped():
    rivers = (
        LineString([(0, 400), (100, 400.5), (400, 400.5), (400, 800)]),
        LineString([(0, 400.2), (900, 400.2)]),
        LineString([(0, 600), (100, 600), (600, 600)]),
        LineString([(300, 600.5), (900, 600.5)]),
    )
    cleanup = Cleanup(tolerance=1.0)
    cleaned = W.clean_lines(inputs(grid(100, 10.0), rivers=rivers), MeshOptions(), cleanup)
    want = EXPECTED["stub"]
    assert (cleanup.cut_ends, cleanup.snapped_ends, cleanup.merged_vertices) == (
        want["cut"],
        want["snapped"],
        want["merged"],
    )
    assert [coords(line) for line in cleaned.rivers] == want["rivers"]


def test_a_clean_input_passes_unchanged():
    clean = inputs(grid(100, 10.0), rivers=(LineString([(0, 500), (1000, 500)]),))
    cleanup = Cleanup(tolerance=1.0)
    assert W.clean_lines(clean, MeshOptions(), cleanup) is clean
    assert W.drop_small_holes(clean, size_const, cleanup) is clean
    assert cleanup.notes() == ()


def test_one_note_per_kind_of_change():
    cleanup = Cleanup(tolerance=1.0, merged_vertices=1, cut_ends=1, snapped_ends=1, dropped_holes=2)
    assert len(set(cleanup.notes())) == 4


# -- smoothing of the catchment outline ----------------------------------------------------------

STAIR = Polygon(
    [(0, 0), (50, 0), (50, 10), (40, 10), (40, 20), (30, 20), (30, 30)]
    + [(20, 30), (20, 40), (10, 40), (10, 50), (0, 50)]
)

SMOOTH = [
    pytest.param("stair", STAIR, (), id="stair"),
    pytest.param("stair_pinned", STAIR, (Point(40, 20),), id="stair_pinned"),
    pytest.param("stair_line", STAIR, (LineString([(30, 30), (30, 60)]),), id="stair_line"),
    pytest.param("rect", box(0, 0, 100, 100), (), id="rectangle_stays"),
]


@pytest.mark.parametrize(("name", "polygon", "touching"), SMOOTH)
def test_a_staircase_is_smoothed_as_the_v2_does(name, polygon, touching):
    smooth = W.smooth_polygon(polygon, 10.0, touching)
    want = EXPECTED["smooth"][name]
    assert (smooth is polygon) if want == "same" else coords(smooth) == want


BIG = Polygon(
    [(100, 100), (600, 100), (600, 110), (590, 110), (590, 120), (580, 120), (580, 130)]
    + [(570, 130), (570, 140), (560, 140), (560, 150), (550, 150), (550, 600), (100, 600)]
)

OUTLINES = [
    pytest.param("plain", MeshOptions(), (), None, BIG, id="plain"),
    pytest.param(
        "river_outlet",
        MeshOptions(),
        (LineString([(300, 300), (580, 130)]),),
        Point(560, 150),
        BIG,
        id="river_and_outlet_stay_on_it",
    ),
    pytest.param(
        "ws_face_buffer",
        MeshOptions(families={"watershed_boundary": "face"}),
        (),
        None,
        BIG.buffer(30.0, join_style="mitre"),
        id="buffered_domain",
    ),
]


@pytest.mark.parametrize(("name", "options", "rivers", "outlet", "domain"), OUTLINES)
def test_the_catchment_outline_is_smoothed_as_the_v2_does(name, options, rivers, outlet, domain):
    ip = inputs(grid(100, 10.0), domain=domain, catchment=BIG, rivers=rivers)
    cleanup = Cleanup(tolerance=1.0)
    smooth = W.smooth_catchment(ip, options, cleanup, 10.0, outlet)
    want = EXPECTED["smooth_catchment"][name]
    assert coords(smooth.domain) == want["domain"]
    assert coords(smooth.catchment) == want["watershed"]
    assert cleanup.unsmoothed == want["unsmoothed"]
    assert len(cleanup.smoothed) == (2 if name == "ws_face_buffer" else 1)


# -- geology contacts ------------------------------------------------------------------------------


@pytest.mark.parametrize(("name", "step"), [("exact", 0.0), ("grid", 1e-3)])
def test_the_contacts_of_three_zones(name, step):
    zones = [
        ("a", box(0, 0, 500, 1000)),
        ("b", box(500, 0, 1000, 500)),
        ("c", box(500, 500, 1000, 1000)),
    ]
    got = W.contact_lines(zones, grid=step)
    want = EXPECTED["contacts"][name]
    assert [coords(line) for line in got.lines] == want["lines"]
    assert list(got.zone_left) == want["left"]
    assert list(got.zone_right) == want["right"]


def test_a_contact_runs_with_the_first_key_on_its_left():
    got = W.contact_lines([("west", box(0, 0, 10, 10)), ("east", box(10, 0, 20, 10))])
    (line,) = got.lines
    assert (got.zone_left, got.zone_right) == (("east",), ("west",))
    assert list(line.coords) == [(10.0, 10.0), (10.0, 0.0)]  # east sorts first, runs south


# -- line families -----------------------------------------------------------------------------------


def family_inputs():
    lake = box(300, 300, 500, 500)
    river = LineString([(0, 400), (300, 400), (500, 400), (1000, 400)])
    wall = LineString([(300, 500), (400, 500), (600, 700)])
    contact = GeologyLines((LineString([(700, 0), (700, 1000)]),), ("a",), ("b",))
    catchment = Polygon([(100, 100), (900, 100), (900, 900), (100, 900)])
    return P.prepare_inputs(
        inputs(
            grid(100, 10.0),
            lakes=(("lake", lake),),
            rivers=(river,),
            barriers=(("wall", wall),),
            geology=contact,
            catchment=catchment,
        )
    )


FAMILIES = [
    pytest.param("triangle", MeshOptions(engine="triangle"), id="triangle"),
    pytest.param("catchment", MeshOptions(engine="catchment"), id="lumped_engine_skips_all"),
    pytest.param("voronoi", MeshOptions(engine="voronoi"), id="voronoi_rivers_off_the_lake"),
    pytest.param(
        "triangle_ws",
        MeshOptions(engine="triangle", families={"watershed_boundary": "face", "rivers": "none"}),
        id="catchment_boundary_no_rivers",
    ),
]


@pytest.mark.parametrize(("name", "options"), FAMILIES)
def test_the_requested_families(name, options):
    ip = family_inputs()
    families, notes = W.requested_families(options, ip, ip.domain, pixel=10.0)
    want = EXPECTED["families"][name]
    got = [
        {
            "name": f.name,
            "intent": f.intent,
            "closed": f.closed,
            "lines": [coords(line) for line in f.lines],
            "left": list(f.zone_left),
            "right": list(f.zone_right),
        }
        for f in families
    ]
    assert got == want["families"]
    assert list(notes) == want["notes"]


# -- whole plans ------------------------------------------------------------------------------------


def plan_inputs(engine):
    return P.MeshInputs(
        domain=box(0, 0, 620, 620),
        grid=RasterGrid(0.0, 620.0, 0.0, 620.0, 20.0, 20.0, 31, 31, CRS),
        lakes=(("lake", box(300, 250, 400, 330)),),
        rivers=(LineString([(0, 120), (150, 130), (300, 140), (320, 330), (320, 620)]),),
        barriers=(
            ("a", LineString([(450, 150), (450, 250), (400, 290), (350, 330)])),
            ("b", LineString([(100, 400), (200, 400), (250, 500)])),
        ),
        catchment=Polygon([(40, 40), (580, 40), (580, 580), (40, 580)])
        if engine == "catchment"
        else None,
    )


PLANS = [
    pytest.param(
        "triangle_river",
        MeshOptions(engine="triangle", cell_size=60.0, river_cell_size=30.0, river_band=90.0),
        id="triangle",
    ),
    pytest.param("voronoi_lake", MeshOptions(engine="voronoi", cell_size=50.0), id="voronoi"),
    pytest.param("regular", MeshOptions(engine="regular"), id="regular"),
    pytest.param("catchment", MeshOptions(engine="catchment"), id="catchment"),
]


@pytest.mark.parametrize(("name", "options"), PLANS)
def test_a_plan_is_the_v2_request(name, options):
    if options.engine in P.GRADED:
        needs_sizing()
    mesh_plan = P.plan(options, plan_inputs(options.engine))
    want = EXPECTED["plans"][name]
    assert mesh_plan.nominal_size == want["nominal"]
    assert coords(mesh_plan.domain) == want["domain"]
    assert [n for n in mesh_plan.notes if "floor" not in n] == want["notes"]
    assert P.resolved_sizes(options, mesh_plan) == want["sizes"]
    assert [
        {
            "name": f.name,
            "intent": f.intent,
            "closed": f.closed,
            "lines": [coords(line) for line in f.lines],
        }
        for f in mesh_plan.lines
    ] == want["lines"]
    assert (None if mesh_plan.size_field is None else sha(mesh_plan.size_field.values)) == want[
        "size"
    ]
    assert (None if mesh_plan.catchment is None else coords(mesh_plan.catchment)) == want[
        "catchment"
    ]
    assert mesh_plan.seed == 0


def lake_island():
    g = RasterGrid(0.0, 610.0, 0.0, 610.0, 610.0 / 31, 610.0 / 31, 31, 31, CRS)
    sizing = needs_sizing()
    wall = LineString([(420, 300), (360, 300), (260, 300), (250, 300)])
    return (
        MeshInputs(
            domain=box(0, 0, 610, 610),
            grid=g,
            lakes=(("reservoir", Polygon([(360, 300), (360, 260), (260, 260), (260, 300)])),),
            cutoff_walls=(("reservoir", wall),),
            barriers=(("dam", LineString([(480, 200), (480, 420)])),),
            lake_structures=(sizing.LakeStructure("voile", "reservoir", wall, 15.0, 120.0),),
        ),
        MeshOptions(
            engine="triangle",
            cell_size=60.0,
            lake_refinement={
                "enabled": True,
                "cell_size": 30.0,
                "dam_cell_size": 15.0,
                "dam_buffer": 60.0,
            },
        ),
    )


def island():
    g = RasterGrid(0.0, 610.0, 0.0, 610.0, 610.0 / 31, 610.0 / 31, 31, 31, CRS)
    return MeshInputs(domain=box(0, 0, 610, 610), grid=g), MeshOptions(
        engine="triangle", cell_size=30.0
    )


@pytest.mark.parametrize(
    ("case", "build"), [("lake_island", lake_island), ("island_boussinesq", island)]
)
def test_the_oracle_plans(case, build):
    ip, options = build()
    mesh_plan = P.plan(options, ip)
    want = EXPECTED["oracle"][case]
    assert mesh_plan.nominal_size == want["nominal"]
    assert sha(mesh_plan.size_field.values) == want["size"]
    assert [
        {"name": f.name, "closed": f.closed, "lines": [coords(line) for line in f.lines]}
        for f in mesh_plan.lines
    ] == want["lines"]
    assert [n for n in mesh_plan.notes if "floor" not in n] == want["notes"]
    assert P.resolved_sizes(options, mesh_plan) == want["sizes"]


# -- what the planner reads besides the families ---------------------------------------------------


def test_a_switched_off_lake_refinement_is_read_as_absent():
    needs_sizing()
    g = RasterGrid(0.0, 620.0, 0.0, 620.0, 20.0, 20.0, 31, 31, CRS)
    ip = MeshInputs(domain=box(0, 0, 620, 620), grid=g, lakes=(("l", box(200, 200, 300, 300)),))
    off = MeshOptions(engine="triangle", cell_size=60.0, lake_refinement={"enabled": False})
    bare = MeshOptions(engine="triangle", cell_size=60.0)
    assert np.array_equal(P.plan(off, ip).size_field.values, P.plan(bare, ip).size_field.values)


def test_a_triangulation_read_is_meshed_as_it_is():
    vertices = np.array([[0.0, 0.0], [100.0, 0.0], [100.0, 100.0], [0.0, 100.0]])
    triangles = np.array([[0, 1, 2], [0, 2, 3]], dtype=np.int64)
    ip = inputs(
        grid(10, 10.0), domain=box(-5, -5, 5, 5), triangulation=Triangulation(vertices, triangles)
    )
    mesh_plan = P.plan(MeshOptions(engine="triangle", triangle={"path": "x.msh"}), ip)
    assert mesh_plan.size_field is None
    assert mesh_plan.nominal_size == 10.0
    assert mesh_plan.domain.equals(box(0, 0, 100, 100))
    assert mesh_plan.triangulation is ip.triangulation


def test_a_lumped_engine_gets_the_catchment_outline():
    catchment = Polygon([(10, 10), (90, 10), (90, 90), (10, 90)])
    ip = inputs(grid(10, 10.0), catchment=catchment)
    assert P.plan(MeshOptions(engine="catchment"), ip).catchment is catchment
    assert P.plan(MeshOptions(engine="regular"), ip).catchment is None


def test_the_smoothed_catchment_is_none_when_nothing_is_smoothed():
    ip = inputs(grid(10, 10.0), catchment=BIG)
    assert P.smoothed_catchment(MeshOptions(engine="regular"), ip) is None
    assert P.smoothed_catchment(MeshOptions(engine="triangle"), ip) is not BIG
