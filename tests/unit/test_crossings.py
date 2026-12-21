"""Crossings laws: the kind of a BD TOPO segment follows its level above the ground, the ROE
keeps the existing obstacles with their drop, the paging ends on the announced total, a file
reads into the fixed columns, refusals.

The WFS services are played by a fake `http.get`, so no connection is opened; the paging and
the record rules under test are the real ones.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from hydromodpy.call import Call
from hydromodpy.data import crossings as cr
from hydromodpy.data import hydrography as hy
from hydromodpy.data.source import Request
from hydromodpy.errors import DataError


class Reply:
    def __init__(self, body: bytes, status: int = 200):
        self.content = body
        self.status_code = status


def _hits(n: int) -> Reply:
    return Reply(f'<wfs:FeatureCollection numberMatched="{n}"/>'.encode())


@pytest.mark.parametrize(
    ("code", "kind"),
    [
        ("1.1", "dam"),
        ("1.1.7", "dam"),
        ("1.2.X", "weir"),
        ("1.4.1", "weir"),  # the sill under a bridge is a drop of the bed
        ("1.3", "other"),
        ("1.5", "other"),
        (None, "other"),
        ("", "other"),
    ],
)
def test_roe_kind(code, kind):
    assert cr.roe_kind(code) == kind


def _feature(fid, position, **props):
    return {
        "id": fid,
        "geometry": {"type": "LineString", "coordinates": [[0, 0, 5], [10, 0, 5]]},
        "properties": {"position_par_rapport_au_sol": position, **props},
    }


def test_bdtopo_records_follow_the_structure_rules(monkeypatch):
    roads = {
        "features": [
            _feature("r1", "0", etat_de_l_objet="En service", nature="Route a 1 chaussee"),
            _feature("r2", "1", etat_de_l_objet="En service", nom_collaboratif_gauche=" Pont "),
            _feature("r3", "-2", etat_de_l_objet="En service"),
            _feature("r4", "0", etat_de_l_objet="En service", nature="Escalier"),
            _feature("r5", "0", etat_de_l_objet="En service", nature="Bac ou liaison"),
            _feature("r6", "0", etat_de_l_objet="Projet"),
            _feature("r7", "0", etat_de_l_objet="En service", fictif=True),
        ]
    }
    rails = {"features": [_feature("v1", "0", etat_de_l_objet="En service")]}
    asked = []

    def fake(call, url, params=None, *, timeout=None, **kw):
        asked.append(params)
        layer = params["TYPENAMES"]
        if params.get("RESULTTYPE") == "hits":
            return _hits(len((roads if layer == cr.ROAD_LAYER else rails)["features"]))
        body = roads if layer == cr.ROAD_LAYER else rails
        start = int(params["STARTINDEX"])
        page = body["features"][start : start + int(params["COUNT"])]
        return Reply(json.dumps({"features": page}).encode())

    monkeypatch.setattr(hy.http, "get", fake)
    frame = cr._bdtopo_records(Call.local("."), (0, 0, 1, 1), page_size=3)
    # a segment above the ground is a bridge, below it a tunnel (other), at 0 its layer kind
    assert frame["kind"].tolist() == ["road", "bridge", "other", "railway"]
    assert frame["name"].tolist() == ["", "Pont", "", ""]
    assert frame["source"].unique().tolist() == ["bdtopo"]
    assert frame.geometry.iloc[0].has_z is False
    assert str(frame.crs) == "EPSG:2154"
    # STARTINDEX moves by COUNT whatever arrived: 0, 3, 6 for the 7 roads
    starts = [
        p["STARTINDEX"] for p in asked if p["TYPENAMES"] == cr.ROAD_LAYER and "STARTINDEX" in p
    ]
    assert starts == ["0", "3", "6"]


GML = """<wfs:FeatureCollection xmlns:wfs="http://www.opengis.net/wfs/2.0"
  xmlns:gml="http://www.opengis.net/gml/3.2" xmlns:sa="http://xml.sandre.eaufrance.fr/">
  <wfs:member><sa:ObstEcoul_FXX gml:id="o1"><sa:LbEtOuvrage>Existant</sa:LbEtOuvrage>
    <sa:CdTypeOuvrage>1.2.1</sa:CdTypeOuvrage><sa:HautChutEtObstEcoul>1.5</sa:HautChutEtObstEcoul>
    <sa:NomPrincipalObstEcoul>Moulin</sa:NomPrincipalObstEcoul>
    <gml:Point gml:id="p1"><gml:pos>100.0 200.0</gml:pos></gml:Point></sa:ObstEcoul_FXX></wfs:member>
  <wfs:member><sa:ObstEcoul_FXX gml:id="o2"><sa:LbEtOuvrage>Detruit entierement</sa:LbEtOuvrage>
    <sa:CdTypeOuvrage>1.1</sa:CdTypeOuvrage>
    <gml:Point gml:id="p2"><gml:pos>1.0 2.0</gml:pos></gml:Point></sa:ObstEcoul_FXX></wfs:member>
  <wfs:member><sa:ObstEcoul_FXX gml:id="o3"><sa:LbEtOuvrage>Existant</sa:LbEtOuvrage>
    <sa:CdTypeOuvrage>1.1.7</sa:CdTypeOuvrage><sa:HautChutEtObstEcoul></sa:HautChutEtObstEcoul>
    <gml:Point gml:id="p3"><gml:pos>3.0 4.0</gml:pos></gml:Point></sa:ObstEcoul_FXX></wfs:member>
</wfs:FeatureCollection>"""


def test_roe_keeps_the_existing_obstacles_with_their_drop(monkeypatch):
    def fake(call, url, params=None, *, timeout=None, **kw):
        return _hits(3) if params.get("RESULTTYPE") == "hits" else Reply(GML.encode())

    monkeypatch.setattr(hy.http, "get", fake)
    frame = cr._roe_records(Call.local("."), (0, 0, 1, 1), page_size=10)
    assert frame["kind"].tolist() == ["weir", "dam"]  # the destroyed one is left out
    assert frame["name"].tolist() == ["Moulin", ""]
    assert frame["drop_m"].iloc[0] == 1.5
    assert frame["drop_m"].isna().tolist() == [False, True]
    assert (frame.geometry.x.tolist(), frame.geometry.y.tolist()) == ([100.0, 3.0], [200.0, 4.0])


@pytest.mark.parametrize(
    ("pages", "message"),
    [
        ([Reply(b"<ows:ExceptionReport>bad box</ows:ExceptionReport>")], "refused"),
        ([Reply(b'<wfs:FeatureCollection numberReturned="0"/>')], "without numberMatched"),
        ([_hits(2)] + [Reply(json.dumps({"features": []}).encode())] * 3, "announced 2"),
        (
            [_hits(2), Reply(json.dumps({"features": [{"id": "a"}, {"id": "a"}]}).encode())],
            "repeated",
        ),
        ([Reply(b"oops", status=500)], "HTTP 500"),
    ],
)
def test_wfs_refusals(monkeypatch, pages, message):
    replies = iter(pages)
    monkeypatch.setattr(hy.http, "get", lambda *a, **k: next(replies))
    with pytest.raises(DataError, match=message) as error:
        list(
            hy.wfs_pages(
                Call.local("."),
                "u",
                "layer",
                (0, 0, 1, 1),
                page_size=2,
                sort_by="id",
                parse_page=lambda b: json.loads(b)["features"],
                identify=lambda f: f["id"],
                label="WFS",
                timeout=1.0,
            )
        )
    assert error.value.code == "E204"


# -- the file source ---------------------------------------------------------------------------


def _write(tmp_path, kinds, crs="EPSG:2154", file="c.gpkg", **columns):
    import geopandas as gpd
    from shapely.geometry import Point

    data = {"kind": kinds, **columns}
    frame = gpd.GeoDataFrame(data, geometry=[Point(i, i) for i in range(len(kinds))], crs=crs)
    frame.to_file(tmp_path / file)
    return Path(file)


def test_the_file_source_reads_the_fixed_columns(tmp_path):
    path = _write(tmp_path, [" Road", "WEIR"], drop_m=["1.5", "n/a"], name=["A", "B"])
    request = Request(variable="crossings", folder=tmp_path)
    loaded = cr.SOURCES["crossings_file"](
        cr.CrossingsFile(path=path), request, Call.local(tmp_path)
    )
    frame = loaded.features
    assert list(frame.columns) == ["kind", "source", "name", "drop_m", "geometry"]
    assert frame["kind"].tolist() == ["road", "weir"]  # lower case, trimmed
    assert frame["name"].tolist() == ["A", "B"]
    assert frame["source"].tolist() == ["file", "file"]
    assert frame["drop_m"].iloc[0] == 1.5 and frame["drop_m"].isna().tolist() == [False, True]
    assert loaded.files == (tmp_path / "c.gpkg",)


def test_a_file_without_a_kind_column_is_refused(tmp_path):
    import geopandas as gpd
    from shapely.geometry import Point

    gpd.GeoDataFrame(geometry=[Point(0, 0)], crs="EPSG:2154").to_file(tmp_path / "n.gpkg")
    request = Request(variable="crossings", folder=tmp_path)
    with pytest.raises(DataError, match="no 'kind' column") as error:
        cr.SOURCES["crossings_file"](
            cr.CrossingsFile(path=Path("n.gpkg")), request, Call.local(tmp_path)
        )
    assert error.value.code == "E201"


def test_an_unknown_kind_is_refused(tmp_path):
    path = _write(tmp_path, ["road", "tunnel"])
    request = Request(variable="crossings", folder=tmp_path)
    with pytest.raises(DataError, match="tunnel") as error:
        cr.SOURCES["crossings_file"](cr.CrossingsFile(path=path), request, Call.local(tmp_path))
    assert error.value.code == "E201"


def test_a_missing_file_is_refused(tmp_path):
    from hydromodpy.errors import NotFoundError

    request = Request(variable="crossings", folder=tmp_path)
    with pytest.raises(NotFoundError) as error:
        cr.SOURCES["crossings_file"](
            cr.CrossingsFile(path=Path("nothing.gpkg")), request, Call.local(tmp_path)
        )
    assert error.value.code == "E211"


@pytest.mark.parametrize(
    "entry",
    [{"source": "bdtopo", "page_size": 0}, {"source": "roe", "x": 1}, {"source": "file"}],
)
def test_options_refuse(entry):
    with pytest.raises(ValidationError):
        cr.CrossingsData(sources=[entry])


def test_sources_and_sections():
    assert sorted(cr.SOURCES) == [
        "crossings_bdtopo", "crossings_file", "crossings_roe", "crossings_url",
    ]  # fmt: skip
    assert cr.SECTIONS == {"crossings": cr.CrossingsData}
