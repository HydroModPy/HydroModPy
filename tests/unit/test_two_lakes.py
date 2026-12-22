"""Two lakes on two streams: the reaches, the drains and the spillways find their own lake.

One lake cannot show a shift in the numbering of the lakes, two can. The ground slopes to the
east with two valleys. Each valley holds a stream, a lake in the middle and a stream below it.
The last column takes the water of the north to the south, where it leaves:

    row 2:   ~~~~~~~~ [ north ] ~~~~~~~~+
                                        |
    row 7:   ~~~~~~~~ [ south ] ~~~~~~~~+~~>
"""

from __future__ import annotations

import geopandas
import numpy as np
import pandas
import pytest
from shapely.geometry import box

from hydromodpy.data.source import Loaded
from hydromodpy.model import ModelOptions, build
from hydromodpy.model.column import Column
from hydromodpy.terrain.dem import Raster, Site
from hydromodpy.time import undated
from tests.unit.test_lake_cells import quads

NROW, NCOL, SIZE = 10, 16, 10.0
VALLEYS = {"north": 2, "south": 7}  # the row of the stream of each lake
LAKE_COLUMNS = (7, 8)
EAST, SOUTH, NORTH = 2, 8, 128  # codes of the D8 pointer

ROW, COL = np.mgrid[0:NROW, 0:NCOL]
VALLEY_ROW = np.where(ROW < 5, VALLEYS["north"], VALLEYS["south"])
GROUND = 20.0 - 0.1 * COL + 0.5 * np.abs(ROW - VALLEY_ROW)
GROUND[:, -1] = 17.0 + 0.1 * np.abs(ROW[:, -1] - VALLEYS["south"])


def cell(row: int, col: int) -> int:
    return row * NCOL + col


def the_site() -> Site:
    transform = (SIZE, 0.0, 0.0, 0.0, -SIZE, SIZE * NROW)

    def raster(values) -> Raster:
        return Raster(np.asarray(values), transform, "EPSG:2154", None)

    pointer = np.where(ROW == VALLEY_ROW, EAST, np.where(ROW < VALLEY_ROW, SOUTH, NORTH))
    pointer[: VALLEYS["south"], -1] = SOUTH
    links = np.where(ROW == VALLEY_ROW, np.where(ROW < 5, 1, 2), 0)
    area = np.where(ROW == VALLEY_ROW, 5 * (COL + 1), 1)
    return Site(
        dem=GROUND,
        xmin=0.0,
        ymax=SIZE * NROW,
        dx=SIZE,
        dy=SIZE,
        crs="EPSG:2154",
        nodata=-9999.0,
        outline=None,
        outlet=(SIZE * NCOL, 25.0),
        routed=raster(GROUND),
        pointer=raster(pointer.astype(np.int16)),
        rasters={
            "dem_stream_link_id_full": raster(links.astype(np.int32)),
            "dem_acc_cells": raster(area.astype(np.float32)),
        },
    )


def the_lakes() -> dict[str, Loaded]:
    west, east = SIZE * LAKE_COLUMNS[0], SIZE * (LAKE_COLUMNS[-1] + 1)
    shapes = {
        name: box(west, SIZE * (NROW - row - 1), east, SIZE * (NROW - row))
        for name, row in VALLEYS.items()
    }
    curve = {"stage": [0, 25], "volume": [0, 5e3], "sarea": [100, 200]}
    return {
        "lake_geometry": Loaded(
            "lake_geometry",
            features=geopandas.GeoDataFrame(
                {"lake_id": list(shapes)}, geometry=list(shapes.values()), crs="EPSG:2154"
            ),
        ),
        "lake_abacus": Loaded(
            "lake_abacus",
            features=pandas.concat(
                [pandas.DataFrame({"lake_id": name} | curve) for name in shapes]
            ),
        ),
    }


def lake_options(name: str) -> dict:
    below = [SIZE * (LAKE_COLUMNS[-1] + 1.5), SIZE * (NROW - VALLEYS[name] - 0.5)]
    mover = {"downstream_reach": True, "discharge_at": below}
    return {
        "bed_leakance": 1e-6,
        "initial_stage": 19.0,
        "outlets": [{"type": "weir", "crest": 19.0, "width": 2.0, "mover": mover}],
    }


@pytest.fixture(scope="module", params=[("north", "south"), ("south", "north")], ids="-".join)
def two_lakes(request):
    """The Model with its two lakes declared in one order, then in the other."""
    grid = quads(NROW, NCOL, SIZE, SIZE)
    ground = GROUND.ravel()
    column = Column(
        ground=ground,
        top=ground,
        botm=np.stack([ground - 5.0, ground - 10.0]),
        idomain=np.ones((2, ground.size), dtype=np.int32),
    )
    options = ModelOptions(
        K="1e-4 m/s",
        drain={},
        lakes={name: lake_options(name) for name in request.param},
        streams={"net": {"outlet_keepout": "0 m", "lake_feeder_snap": "0 m"}},
    )
    return build(options, undated(), grid, the_site(), lambda *_: column, loaded=the_lakes())


def test_each_stream_feeds_the_lake_of_its_valley(two_lakes):
    network = two_lakes.rivers[0]
    fed = {
        int(network.cell[t.from_id]): two_lakes.lakes[t.to_id].id
        for t in two_lakes.transfers
        if (t.from_kind, t.to_kind) == ("reach", "lake")
    }
    shore = LAKE_COLUMNS[0] - 1
    assert fed == {cell(row, shore): name for name, row in VALLEYS.items()}


def test_each_spillway_feeds_the_stream_below_its_lake(two_lakes):
    network = two_lakes.rivers[0]
    outlets = {o.index: lake.id for lake in two_lakes.lakes for o in lake.outlets}
    fed = {
        outlets[t.from_id]: int(network.cell[t.to_id])
        for t in two_lakes.transfers
        if (t.from_kind, t.to_kind) == ("lake", "reach")
    }
    below = LAKE_COLUMNS[-1] + 1
    assert fed == {name: cell(row, below) for name, row in VALLEYS.items()}


def test_the_drainage_of_the_banks_goes_to_the_lake_of_the_valley(two_lakes):
    drains = two_lakes.boundaries[-1].cells
    fed = {}
    for t in two_lakes.transfers:
        if (t.from_kind, t.to_kind) == ("drain", "lake"):
            fed.setdefault(two_lakes.lakes[t.to_id].id, set()).add(int(drains[t.from_id]))
    north = set(range(cell(5, 0)))
    assert fed["north"] and fed["north"] <= north
    assert fed["south"] and not fed["south"] & north
