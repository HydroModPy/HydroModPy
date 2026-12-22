"""The model of project.toml written in Python only, no TOML: a plain dict given to the config
loader. The same steps then run: prepare, a look at the layers, a run. It ends with K divided
by ten under the cells of one geology of the box, a new run, and the difference of water table.

    python py2_without_a_toml.py
"""

# %% Setup

import dataclasses
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely

import hydromodpy as hmp

HERE = Path(__file__).resolve().parent
FIGURES = HERE / "summary" / "figures"
FIGURES.mkdir(parents=True, exist_ok=True)

# %% The project as a dict

# The same tables as project.toml. A relative path is read from HERE, the root of the project.
PROJECT = {
    "run": {"name": "canut_py2"},
    "site": {
        "name": "canut",
        "gauge": "CANUT",
        "crs": "EPSG:2154",
        "conditioning": "breach",
        "outlet": [327816.965, 6777886.670],
        "snap_window": "150 m",
        "buffer": "10 %",
    },
    "data": {
        "dem": {"sources": [{"source": "file", "path": "../../data/dem/DEM_armorican_massif.tif"}]},
        "hydrography": {
            "sources": [
                {"source": "file", "path": "../../data/hydrography/canut_stream_network.gpkg"}
            ]
        },
        "discharge": {
            "sources": [{"source": "file", "path": "../../data/hydrometry", "stations": ["CANUT"]}]
        },
    },
    "model": {
        "thickness": "50 m",
        "layers": {"n": 5, "growth": 1.5},
        "drain": True,
        "recharge": "0.9589041096 mm/day",
        "K": {"value": "2e-5 m/s", "profile": {"depth": "20 m", "read_at": "top"}},
        "Sy": {"value": 0.01, "profile": {"depth": "20 m", "read_at": "top"}},
    },
    "transport": {
        "particles": {"solver": "modflow6_prt", "porosity": 0.01, "stop_time": "1000 years"}
    },
}

project = hmp.config.from_dict(PROJECT, HERE)

# %% Prepare, and look at the layers

prepared = hmp.prepare(project)
model, grid = prepared.model, prepared.grid
top, botm = model.column.top, model.column.botm
tops = np.vstack([top, botm[:-1]])
layers = pd.DataFrame(
    {
        "thickness (m)": (tops - botm).mean(axis=1),
        "K (m/s)": model.K.mean(axis=1),
    },
    index=pd.RangeIndex(1, len(botm) + 1, name="layer"),
)
print(layers.to_string(float_format="{:.3g}".format))

# %% The run of the dict

run = hmp.run(project)
print(run.name, run.status)
water_table = run.field("water_table_altitude")
print(f"water table {float(water_table.min()):.1f} to {float(water_table.max()):.1f} m")

# %% K divided by ten under the cells of one geology

# The 1M geology of the box holds two lithologies; the quartzite is the one of the north.
geo = gpd.read_file(HERE / "../../data/geology/GEO1M.shp")
quartzite = geo[geo["LITHOLOGIE"] == "quartzites, grès, arkoses, schistes"].union_all()
centres = grid.centres
cells = shapely.contains_xy(quartzite, centres[:, 0], centres[:, 1])
print(f"{int(cells.sum())} cells of the {grid.n_cells} of the box are quartzite")
K = model.K.copy()
K[:, cells] /= 10
changed = hmp.config.from_dict(PROJECT | {"run": {"name": "canut_py2_quartzite"}}, HERE)
run2 = hmp.run(changed, model=dataclasses.replace(model, K=K))
print(run2.name, run2.status)

diff = run2.field("water_table_altitude") - water_table
print(
    f"water table: {float(diff.mean()):+.2f} m over the box, "
    f"{float(diff.values.ravel()[cells].mean()):+.2f} m under the quartzite, "
    f"from {float(diff.min()):+.2f} to {float(diff.max()):+.2f} m"
)
fig = hmp.figures.cells(run2, diff.isel(time=0).values, label="water table change (m)")
fig.savefig(FIGURES / "water_table_change.png")
