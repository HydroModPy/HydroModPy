"""The validation cases, one file per problem. `CASES` gathers the dict at the end of each file."""

from . import (
    brutsaert_recession_1d,
    circular_island_2d,
    confined_wells_2d,
    dupuit_fixed_head_1d,
    dupuit_recharge_1d,
    hantush_recharge_mound_2d,
    hillslope_interception_1d,
    k_tensor_2d,
    late_time_unconfined_pumping_2d,
    linear_drainage_1d,
    linear_reservoir,
    linearized_unconfined_1d,
    patch_test_skewed_triangles,
    piecewise_k_1d,
    seepage_limit_1d,
    sloping_substratum_1d,
    stream_depletion_glover_balmer_2d,
    transport_1d,
)

CASES = (
    brutsaert_recession_1d.CASES
    | circular_island_2d.CASES
    | confined_wells_2d.CASES
    | dupuit_fixed_head_1d.CASES
    | dupuit_recharge_1d.CASES
    | hantush_recharge_mound_2d.CASES
    | hillslope_interception_1d.CASES
    | k_tensor_2d.CASES
    | late_time_unconfined_pumping_2d.CASES
    | linear_drainage_1d.CASES
    | linear_reservoir.CASES
    | linearized_unconfined_1d.CASES
    | patch_test_skewed_triangles.CASES
    | piecewise_k_1d.CASES
    | seepage_limit_1d.CASES
    | sloping_substratum_1d.CASES
    | stream_depletion_glover_balmer_2d.CASES
    | transport_1d.CASES
)
