"""One analytical case per file, played on the grid by ``grid.py``; ``CASES`` is the registry."""

from . import (  # noqa: E402
    dupuit_circular_island_ocean_2d,
    dupuit_divide_river_1d,
    dupuit_fixed_head_1d,
    lu_recharge_step_1d,
)

CASES = {
    module.CASE.id: module.CASE
    for module in (
        dupuit_fixed_head_1d,
        dupuit_divide_river_1d,
        dupuit_circular_island_ocean_2d,
        lu_recharge_step_1d,
    )
}
