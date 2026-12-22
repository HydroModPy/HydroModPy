"""Many catchments with one model: the sites table, the campaign, the Slurm array.

    import hydromodpy as hmp
    sites = hmp.campaign.sites.read("sites.gpkg")
    table = hmp.campaign.run(sites, "project.toml", name="k_sy")

A site is one row of a GeoDataFrame; a campaign plays one case per site in its own
process and gives the result table, written in `campaigns/` of the project.
"""

from .calibrate import calibrate
from .run import run, run_project
from .sites import read, table, values_of, with_calibrated, write

__all__ = [
    "calibrate",
    "read",
    "run",
    "run_project",
    "table",
    "values_of",
    "with_calibrated",
    "write",
]
