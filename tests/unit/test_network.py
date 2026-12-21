"""The stream network criterion on arrays, against the v2.

Every expected number was computed once with the v2 (`catchment/stream_network`) on the
same inputs and pasted in `EXPECTED`. The bench is a small valley on a quad mesh: the
surface is `100 - row + 2 |col - 3|`, so water runs along column 3 towards the last row and
every receiver is known by hand. The oracle rows rebuild a snapshot of the v2 runs and
skip when the files are missing.
"""

from __future__ import annotations

import json
import warnings
from pathlib import Path

import numpy as np
import pytest

from hydromodpy.errors import TerrainError
from hydromodpy.terrain import network as N
from hydromodpy.terrain import network_extent as E

N_ROWS, N_COLS, CELL, AXIS = 9, 7, 10.0, 3

EXPECTED = json.loads(
    '{"release":[0.0,0.0,3.0577504822901877e-07,0.0,0.0,0.0,0.0,0.0,1.0705587631326237e-06,0.'
    "0,0.0,0.0,0.0,0.0,2.935275814655144e-07,3.138669906921472e-07,0.0,2.267549797183054e-07,"
    "3.967577683894494e-07,0.0,0.0,1.0652314208373755e-06,0.0,0.0,6.449826814580041e-07,0.0,0"
    ".0,7.798841672240713e-07,0.0,6.897002867792083e-07,0.0,0.0,6.230497755258564e-07,6.54737"
    "4324650892e-07,0.0,5.951873915354022e-07,0.0,5.807470019260644e-07,6.362449255698115e-07"
    ",0.0,4.936647929941859e-07,1.1960041855160953e-07,6.277499332135032e-07,3.05232492450087"
    "87e-07,0.0,4.886972304167368e-07,4.804731641328024e-07,0.0,4.92970443955209e-07,0.0,0.0,"
    "0.0,1.932921087514138e-07,0.0,1.0214274620337818e-06,0.0,0.0,0.0,9.42115387098914e-07,0."
    '0,0.0,9.201390416269567e-07,3.5375519476203324e-07],"cost":{"plain":{"components":{"D_so'
    '":20.970562748477143,"D_os":0.0,"J":20.970562748477143,"J_signed":20.970562748477143,"D_'
    'optim":10.485281374238571,"r_optim":1.048528137423857,"r_optim_valid":1.0,"validity_leng'
    'th_m":20.0,"validity_length_provenance":0.0,"D_so_seepage_only":23.824408076964637,"D_so'
    '_median":20.0,"D_so_p90":42.42640687119285,"D_so_top5_share":0.10115705377118173,"D_os_m'
    'edian":0.0,"D_os_p90":0.0,"D_os_top5_share":0.0,"D_so_cell":20.970562748477143,"D_so_are'
    'a":20.97056274847714,"D_os_cell":0.0,"D_os_area":0.0,"h_obs":10.0,"L_cap":92.42640687119'
    '285,"n_seepage":27.0,"n_network_sim":40.0,"n_network_obs":6.0,"n_valid":6.0,"n_excess":3'
    '4.0,"n_missing":0.0,"n_unreachable_so":0.0,"n_unreachable_os":0.0,"frac_unreachable_so":'
    '0.0,"frac_unreachable_os":0.0,"beta_sim_continuity":0.675,"zero_fraction_so":0.15,"zero_'
    'fraction_os":1.0,"frac_outlet_terminated":0.0,"n_outlet_sealed":0.0,"D_so_over_D_os":nul'
    'l,"n_neither":23.0,"overlap_Ea":-4.666666666666667,"overlap_Sa":-4.666666666666667,"over'
    'lap_Na":1.0,"overlap_E":21.777777777777782,"L_sim_m":400.0,"L_obs_m":60.0},"gap":20.9705'
    '62748477143,"status":"ok","pair":[10.485281374238571,0.0],"area_components":{"D_so":20.9'
    '7056274847714,"D_os":0.0,"J":20.97056274847714,"J_signed":20.97056274847714,"D_optim":10'
    '.48528137423857,"r_optim":1.0485281374238569,"r_optim_valid":1.0,"validity_length_m":25.'
    '0,"validity_length_provenance":3.0,"D_so_seepage_only":23.824408076964637,"D_so_median":'
    '20.0,"D_so_p90":42.42640687119285,"D_so_top5_share":0.10115705377118173,"D_os_median":0.'
    '0,"D_os_p90":0.0,"D_os_top5_share":0.0,"D_so_cell":20.970562748477143,"D_so_area":20.970'
    '56274847714,"D_os_cell":0.0,"D_os_area":0.0,"h_obs":10.0,"L_cap":92.42640687119285,"n_se'
    'epage":27.0,"n_network_sim":40.0,"n_network_obs":6.0,"n_valid":6.0,"n_excess":34.0,"n_mi'
    'ssing":0.0,"n_unreachable_so":0.0,"n_unreachable_os":0.0,"frac_unreachable_so":0.0,"frac'
    '_unreachable_os":0.0,"beta_sim_continuity":0.675,"zero_fraction_so":0.15,"zero_fraction_'
    'os":1.0,"frac_outlet_terminated":0.0,"n_outlet_sealed":0.0,"D_so_over_D_os":null,"n_neit'
    'her":23.0,"overlap_Ea":-4.666666666666667,"overlap_Sa":-4.666666666666667,"overlap_Na":1'
    '.0,"overlap_E":21.777777777777782,"L_sim_m":400.0,"L_obs_m":60.0},"diag":{"alpha_obs_clo'
    'sure":1.0,"alpha_obs_closure_catchment":1.0,"frac_obs_outside_catchment":0.0,"frac_reach'
    'able_obs_raw":1.0,"catchment_mismatch":null,"basin_mismatch":null,"n_outlet_sealed":0.0,'
    '"R_mean_m_s":1e-09},"outlet":59,"catchment":[0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17'
    ",18,19,20,21,22,23,24,25,26,27,28,29,30,31,32,33,34,35,36,37,38,39,40,41,42,43,44,45,46,"
    '47,48,49,50,51,52,53,54,55,56,57,58,59,60,61,62],"h_obs":10.0,"cap":92.42640687119285,"n'
    'et":[2,8,10,14,15,16,17,18,21,22,23,24,27,29,30,31,32,33,35,37,38,39,40,41,42,43,45,46,4'
    '7,48,50,51,52,53,54,58,59,60,61,62],"seep":[2,8,14,15,17,18,21,24,27,29,32,33,35,37,38,4'
    '0,41,42,43,45,46,48,52,54,58,61,62],"cont":0.675},"sparse":{"components":{"D_so":20.3775'
    '59356667565,"D_os":0.0,"J":20.377559356667565,"J_signed":20.377559356667565,"D_optim":10'
    '.188779678333782,"r_optim":1.0188779678333781,"r_optim_valid":1.0,"validity_length_m":20'
    '.0,"validity_length_provenance":0.0,"D_so_seepage_only":24.033304448274095,"D_so_median"'
    ':20.0,"D_so_p90":39.94112549695428,"D_so_top5_share":0.05627070568645826,"D_os_median":0'
    '.0,"D_os_p90":0.0,"D_os_top5_share":0.0,"D_so_cell":20.377559356667565,"D_so_area":20.37'
    '755935666756,"D_os_cell":0.0,"D_os_area":0.0,"h_obs":10.0,"L_cap":92.42640687119285,"n_s'
    'eepage":25.0,"n_network_sim":37.0,"n_network_obs":6.0,"n_valid":6.0,"n_excess":31.0,"n_m'
    'issing":0.0,"n_unreachable_so":0.0,"n_unreachable_os":0.0,"frac_unreachable_so":0.0,"fra'
    'c_unreachable_os":0.0,"beta_sim_continuity":0.6756756756756757,"zero_fraction_so":0.1621'
    '6216216216217,"zero_fraction_os":1.0,"frac_outlet_terminated":0.0,"n_outlet_sealed":0.0,'
    '"D_so_over_D_os":null,"n_neither":26.0,"overlap_Ea":-4.166666666666667,"overlap_Sa":-4.1'
    '66666666666667,"overlap_Na":1.0,"overlap_E":17.361111111111114,"L_sim_m":370.0,"L_obs_m"'
    ':60.0},"gap":20.377559356667565,"status":"ok","pair":[10.188779678333782,0.0],"area_comp'
    'onents":{"D_so":20.37755935666756,"D_os":0.0,"J":20.37755935666756,"J_signed":20.3775593'
    '5666756,"D_optim":10.18877967833378,"r_optim":1.0188779678333781,"r_optim_valid":1.0,"va'
    'lidity_length_m":25.0,"validity_length_provenance":3.0,"D_so_seepage_only":24.0333044482'
    '7409,"D_so_median":20.0,"D_so_p90":39.94112549695428,"D_so_top5_share":0.056270705686458'
    '26,"D_os_median":0.0,"D_os_p90":0.0,"D_os_top5_share":0.0,"D_so_cell":20.377559356667565'
    ',"D_so_area":20.37755935666756,"D_os_cell":0.0,"D_os_area":0.0,"h_obs":10.0,"L_cap":92.4'
    '2640687119285,"n_seepage":25.0,"n_network_sim":37.0,"n_network_obs":6.0,"n_valid":6.0,"n'
    '_excess":31.0,"n_missing":0.0,"n_unreachable_so":0.0,"n_unreachable_os":0.0,"frac_unreac'
    'hable_so":0.0,"frac_unreachable_os":0.0,"beta_sim_continuity":0.6756756756756757,"zero_f'
    'raction_so":0.16216216216216217,"zero_fraction_os":1.0,"frac_outlet_terminated":0.0,"n_o'
    'utlet_sealed":0.0,"D_so_over_D_os":null,"n_neither":26.0,"overlap_Ea":-4.166666666666667'
    ',"overlap_Sa":-4.166666666666667,"overlap_Na":1.0,"overlap_E":17.361111111111114,"L_sim_'
    'm":370.0,"L_obs_m":60.0},"diag":{"alpha_obs_closure":1.0,"alpha_obs_closure_catchment":1'
    '.0,"frac_obs_outside_catchment":0.0,"frac_reachable_obs_raw":1.0,"catchment_mismatch":nu'
    'll,"basin_mismatch":null,"n_outlet_sealed":0.0,"R_mean_m_s":2e-09},"outlet":59,"catchmen'
    't":[0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,3'
    "1,32,33,34,35,36,37,38,39,40,41,42,43,44,45,46,47,48,49,50,51,52,53,54,55,56,57,58,59,60"
    ',61,62],"h_obs":10.0,"cap":92.42640687119285,"net":[2,8,10,14,15,16,17,18,21,22,23,24,27'
    ',29,30,31,32,33,35,37,38,39,40,42,43,45,46,48,50,51,52,54,58,59,60,61,62],"seep":[2,8,14'
    ',15,17,18,21,24,27,29,32,33,35,37,38,40,42,43,45,46,48,54,58,61,62],"cont":0.67567567567'
    '56757},"empty":{"components":{"D_so":null,"D_os":92.42640687119285,"J":92.42640687119285'
    ',"J_signed":-92.42640687119285,"D_optim":null,"r_optim":null,"r_optim_valid":0.0,"validi'
    'ty_length_m":20.0,"validity_length_provenance":0.0,"D_so_seepage_only":null,"D_so_median'
    '":null,"D_so_p90":null,"D_so_top5_share":null,"D_os_median":92.42640687119285,"D_os_p90"'
    ':92.42640687119285,"D_os_top5_share":0.16666666666666666,"D_so_cell":null,"D_so_area":nu'
    'll,"D_os_cell":92.42640687119285,"D_os_area":92.42640687119287,"h_obs":10.0,"L_cap":92.4'
    '2640687119285,"n_seepage":0.0,"n_network_sim":0.0,"n_network_obs":6.0,"n_valid":0.0,"n_e'
    'xcess":0.0,"n_missing":6.0,"n_unreachable_so":0.0,"n_unreachable_os":6.0,"frac_unreachab'
    'le_so":0.0,"frac_unreachable_os":1.0,"beta_sim_continuity":null,"zero_fraction_so":null,'
    '"zero_fraction_os":0.0,"frac_outlet_terminated":0.0,"n_outlet_sealed":0.0,"D_so_over_D_o'
    's":null,"n_neither":57.0,"overlap_Ea":0.0,"overlap_Sa":1.0,"overlap_Na":0.89473684210526'
    '32,"overlap_E":0.0,"L_sim_m":0.0,"L_obs_m":60.0},"gap":-92.42640687119285,"status":"empt'
    'y_network","pair":[0.0,46.21320343559643],"area_components":{"D_so":null,"D_os":92.42640'
    '687119287,"J":92.42640687119285,"J_signed":-92.42640687119285,"D_optim":null,"r_optim":n'
    'ull,"r_optim_valid":0.0,"validity_length_m":25.0,"validity_length_provenance":3.0,"D_so_'
    'seepage_only":null,"D_so_median":null,"D_so_p90":null,"D_so_top5_share":null,"D_os_media'
    'n":92.42640687119285,"D_os_p90":92.42640687119285,"D_os_top5_share":0.16666666666666666,'
    '"D_so_cell":null,"D_so_area":null,"D_os_cell":92.42640687119285,"D_os_area":92.426406871'
    '19287,"h_obs":10.0,"L_cap":92.42640687119285,"n_seepage":0.0,"n_network_sim":0.0,"n_netw'
    'ork_obs":6.0,"n_valid":0.0,"n_excess":0.0,"n_missing":6.0,"n_unreachable_so":0.0,"n_unre'
    'achable_os":6.0,"frac_unreachable_so":0.0,"frac_unreachable_os":1.0,"beta_sim_continuity'
    '":null,"zero_fraction_so":null,"zero_fraction_os":0.0,"frac_outlet_terminated":0.0,"n_ou'
    'tlet_sealed":0.0,"D_so_over_D_os":null,"n_neither":57.0,"overlap_Ea":0.0,"overlap_Sa":1.'
    '0,"overlap_Na":0.8947368421052632,"overlap_E":0.0,"L_sim_m":0.0,"L_obs_m":60.0},"diag":{'
    '"alpha_obs_closure":1.0,"alpha_obs_closure_catchment":1.0,"frac_obs_outside_catchment":0'
    '.0,"frac_reachable_obs_raw":1.0,"catchment_mismatch":null,"basin_mismatch":null,"n_outle'
    't_sealed":0.0,"R_mean_m_s":1.0},"outlet":59,"catchment":[0,1,2,3,4,5,6,7,8,9,10,11,12,13'
    ",14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31,32,33,34,35,36,37,38,39,40,41,42,"
    '43,44,45,46,47,48,49,50,51,52,53,54,55,56,57,58,59,60,61,62],"h_obs":10.0,"cap":92.42640'
    '687119285,"net":[],"seep":[],"cont":null}},"lake":{"components":{"D_so":21.5082694856175'
    '82,"D_os":0.0,"J":21.508269485617582,"J_signed":21.508269485617582,"D_optim":10.75413474'
    '2808791,"r_optim":1.0754134742808792,"r_optim_valid":1.0,"validity_length_m":20.0,"valid'
    'ity_length_provenance":0.0,"D_so_seepage_only":24.7407314645402,"D_so_median":20.0,"D_so'
    '_p90":42.42640687119285,"D_so_top5_share":0.05057852688559086,"D_os_median":0.0,"D_os_p9'
    '0":0.0,"D_os_top5_share":0.0,"D_so_cell":21.508269485617582,"D_so_area":21.5082694856175'
    '82,"D_os_cell":0.0,"D_os_area":0.0,"h_obs":10.0,"L_cap":92.42640687119285,"n_seepage":26'
    '.0,"n_network_sim":39.0,"n_network_obs":5.0,"n_valid":5.0,"n_excess":34.0,"n_missing":0.'
    '0,"n_unreachable_so":0.0,"n_unreachable_os":0.0,"frac_unreachable_so":0.0,"frac_unreacha'
    'ble_os":0.0,"beta_sim_continuity":0.675,"zero_fraction_so":0.1282051282051282,"zero_frac'
    'tion_os":1.0,"frac_outlet_terminated":0.0,"n_outlet_sealed":0.0,"D_so_over_D_os":null,"n'
    '_neither":22.0,"overlap_Ea":-5.8,"overlap_Sa":-5.8,"overlap_Na":1.0,"overlap_E":33.64,"L'
    '_sim_m":390.0,"L_obs_m":50.0},"outlet":59,"catchment":[0,1,2,3,4,5,6,7,8,9,10,11,12,13,1'
    "4,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31,32,33,34,35,36,37,38,39,40,41,42,43"
    ',44,45,46,47,48,49,50,51,52,53,54,55,56,57,58,59,60,61,62],"raw":[42.42640687119285,38.2'
    "842712474619,34.14213562373095,30.0,34.14213562373095,38.2842712474619,42.42640687119285"
    ",42.42640687119285,28.284271247461902,24.14213562373095,20.0,24.14213562373095,28.284271"
    "247461902,42.42640687119285,42.42640687119285,28.284271247461902,14.142135623730951,10.0"
    ",14.142135623730951,28.284271247461902,42.42640687119285,42.42640687119285,28.2842712474"
    "61902,14.142135623730951,0.0,14.142135623730951,28.284271247461902,42.42640687119285,28."
    "284271247461902,28.284271247461902,14.142135623730951,0.0,14.142135623730951,28.28427124"
    "7461902,42.42640687119285,42.42640687119285,14.142135623730951,14.142135623730951,0.0,14"
    ".142135623730951,28.284271247461902,42.42640687119285,38.2842712474619,28.28427124746190"
    "2,0.0,0.0,14.142135623730951,28.284271247461902,38.2842712474619,34.14213562373095,24.14"
    "213562373095,14.142135623730951,0.0,14.142135623730951,24.14213562373095,34.142135623730"
    '95,30.0,20.0,10.0,0.0,10.0,20.0,30.0]},"flowing":{"geo":{"flowing":[0,36,44,43,42,26,0,0'
    ',0,0,0,0,26,32,41,45,29,10,0,0,0,0,0,0],"seep":[0,19,28,33,27,16,0,0,0,0,0,0,13,19,24,27'
    ',17,2,0,0,0,0,0,0],"last":[]},"abs":{"flowing":[0,6,6,7,5,6,0,0,0,0,0,0,4,7,6,8,6,0,0,0,'
    '0,0,0,0],"seep":[0,2,3,5,2,2,0,0,0,0,0,0,0,3,1,2,1,0,0,0,0,0,0,0],"last":[]},"share":{"f'
    'lowing":[0,32,17,20,16,26,0,0,0,0,0,0,26,18,20,14,29,10,0,0,0,0,0,0],"seep":[0,16,12,16,'
    '10,16,0,0,0,0,0,0,13,12,12,6,17,2,0,0,0,0,0,0],"last":[]}},"extent":{"years":[2001,2002]'
    ',"flowing":[[1,1,1,0,2,3,1,0,2,4,2,4,3,3,3,1,2,5,4,4,0,2,3,3,5,5,2,3,4,3,5,5,4,3,1,2,4,4'
    ",5,3,3,4,2,3,4,5,3,5,2,1,4,3,5,5,4,1,2,5,5,5,5,3,0],[0,1,2,2,1,2,2,1,0,3,3,3,3,1,3,2,3,5"
    ",4,1,3,1,3,3,5,1,4,3,1,2,5,6,4,3,3,2,3,3,6,4,4,0,0,2,3,6,4,3,1,2,3,4,6,4,5,3,2,3,5,6,5,4"
    ',1]],"seepage":[[1,1,1,0,2,3,1,0,2,4,1,1,3,3,3,1,0,3,3,3,0,2,0,2,1,3,2,3,4,1,2,2,3,1,1,2'
    ",2,3,2,1,3,4,2,3,2,2,2,2,2,1,4,2,4,2,2,1,2,2,3,2,1,2,0],[0,1,2,2,1,2,2,1,0,2,0,2,1,1,3,1"
    ",3,1,2,1,3,1,2,1,1,1,1,3,1,2,4,1,1,0,3,2,2,2,1,3,1,0,0,1,2,1,2,3,1,2,3,2,1,2,4,3,2,2,1,0"
    ',2,3,1]],"masks":{"maximal":[9,11,17,18,19,24,25,26,28,30,31,32,36,37,38,39,40,41,44,45,'
    '46,47,50,51,52,53,54,57,58,59,60,61],"minimal":[17,24,25,30,31,38,45,47,52,53,54,57,58,5'
    '9,60],"maximal_seepage":[9,28,30,41,50,52,54],"minimal_seepage":[]},"yearly_max":[[9,11,'
    "17,18,19,24,25,28,30,31,32,36,37,38,41,44,45,47,50,52,53,54,57,58,59,60],[17,18,24,26,30"
    ',31,32,38,39,40,45,46,51,52,53,54,58,59,60,61]],"required":1,"net_2002":[17,18,24,26,30,'
    '31,32,38,39,40,45,46,51,52,53,54,58,59,60,61]},"calendars":{"partial":{"years":[2001,200'
    '2,2003],"incomplete":[2000,2004],"outside":[],"n":[12,12,12]},"window":{"years":[2002],"'
    'incomplete":[2000,2004],"outside":[2001,2003],"n":[12]},"window_open_end":{"years":[2002'
    ',2003],"incomplete":[2000,2004],"outside":[2001],"n":[12,12]},"window_short_end":{"years'
    '":[2001],"incomplete":[2000,2004],"outside":[2002,2003],"n":[12]},"one_edge":{"years":[]'
    ',"incomplete":[],"outside":[],"n":[]}},"steps":{"flowing":[1,2,1,1,1],"dry":[1,1,0,1,0],'
    '"parse":[30.0,30.4375,14.0,365.25,null],"quorum":[1,2,2,3,10],"problems":[[],["the maxim'
    'al rule of 12 timestep(s) exceeds the 11 timestep(s) of the shortest complete year","the'
    " minimal rule of 0 dry timestep(s) leaves 11 flowing timestep(s) of 11 for the minimal m"
    "ask, fewer than the 12 the maximal one asks, so the permanent network would be looser th"
    'an the complete one"],["the run holds no complete calendar year"],["the maximal rule of '
    '0 timestep(s) is below one timestep","the minimal rule of -1 dry timestep(s) is negative'
    '"],["the minimal rule of 8 dry timestep(s) leaves 4 flowing timestep(s) of 12 for the mi'
    "nimal mask, fewer than the 6 the maximal one asks, so the permanent network would be loo"
    'ser than the complete one"]]},"validity":[[20.0,"auto",0.0],[60.0,"declared_accuracy",2.'
    '0],[20.0,"auto",0.0],[7.0,"user",3.0]],"spacing":10.0,"spacing_touch":10.0,"heads":{"tra'
    'ced":[0,8,16,24,31,38,45,52,59],"head_cell":[38,8,-1],"snap":[5.385164807134504,7.071067'
    '8118654755,null],"forced":[0],"near":0.7777777777777778,"lost":1,"idx":{"n_heads":3.0,"n'
    '_heads_lost":1.0,"n_cut_ends":0.0,"n_forced_heads":1.0,"head_snap_p90_m":6.9024775113923'
    '78,"heads_trace_near_map_share":0.7777777777777778},"h_obs":10.0,"cand_forced":[-3,0,999'
    '9]},"concat":{"head":[[33.0,60.0],[10.0,20.0],[1000.0,1000.0],[50.0,50.0]],"end":[[35.0,'
    '85.0],[12.0,30.0],[1.0,1.0],[2.0,2.0]],"forced":[-3,0,5,9999],"cut":2,"pts":9},"oracle":'
    '{"val_calibration_network/0001":{"comp":{"J_signed":245.0,"D_so":245.0,"D_os":0.0,"D_opt'
    'im":122.5,"n_valid":60.0,"n_excess":294.0,"n_missing":0.0,"n_seepage":191.0,"L_cap":798.'
    '0,"h_obs":2.0,"frac_outlet_terminated":0.0,"overlap_E":15.210000000000003,"r_optim_valid'
    '":0.0},"nnet":354,"nseep":191,"status":"ok"},"val_calibration_network/twin_network_truth'
    '":{"comp":{"J_signed":57.13725490196079,"D_so":57.13725490196079,"D_os":0.0,"D_optim":28'
    '.568627450980394,"n_valid":60.0,"n_excess":93.0,"n_missing":0.0,"n_seepage":99.0,"L_cap"'
    ':798.0,"h_obs":2.0,"frac_outlet_terminated":0.0,"overlap_E":0.30250000000000005,"r_optim'
    '_valid":0.0},"nnet":153,"nseep":99,"status":"ok"},"example_00/aber_example_00":{"comp":{'
    '"J_signed":-306.52735320590085,"D_so":0.0,"D_os":306.52735320590085,"D_optim":153.263676'
    '60295043,"n_valid":9.0,"n_excess":0.0,"n_missing":93.0,"n_seepage":4.0,"L_cap":2816.7261'
    '88957804,"h_obs":75.0,"frac_outlet_terminated":0.0,"overlap_E":0.06772058823529413,"r_op'
    'tim_valid":0.0},"nnet":13,"nseep":6,"status":"ok"},"demo_frozen/demo":{"comp":{"J_signed'
    '":-50.0,"D_so":0.0,"D_os":50.0,"D_optim":25.0,"n_valid":1.0,"n_excess":0.0,"n_missing":2'
    '.0,"n_seepage":1.0,"L_cap":950.0,"h_obs":50.0,"frac_outlet_terminated":0.0,"overlap_E":0'
    '.29411764705882354,"r_optim_valid":1.0},"nnet":7,"nseep":7,"status":"ok"}}}'
)


def _quad_mesh(nrow, ncol, size):
    per_row = ncol + 1
    corner = (np.arange(nrow)[:, None] * per_row + np.arange(ncol)[None, :]).reshape(-1)
    conn = np.column_stack([corner, corner + 1, corner + per_row + 1, corner + per_row])
    centres = np.column_stack(
        [
            ((np.arange(ncol) + 0.5) * size)[None, :].repeat(nrow, 0).ravel(),
            ((np.arange(nrow) + 0.5) * size)[:, None].repeat(ncol, 1).ravel(),
        ]
    )
    return conn, centres


def _valley():
    rows = np.arange(N_ROWS)[:, None]
    cols = np.arange(N_COLS)[None, :]
    top = (100.0 - rows + 2.0 * np.abs(cols - AXIS)).reshape(-1)
    conn, centres = _quad_mesh(N_ROWS, N_COLS, CELL)
    return top, conn, centres, np.full(top.size, CELL * CELL)


def _cell(row, col):
    return row * N_COLS + col


def _axis_map(first_row=3):
    mask = np.zeros(N_ROWS * N_COLS, dtype=bool)
    for row in range(first_row, N_ROWS):
        mask[_cell(row, AXIS)] = True
    return mask


def _release_stack(n_times=24, seed=7):
    rng = np.random.Generator(np.random.PCG64(seed))
    base = rng.random((n_times, N_ROWS * N_COLS))
    season = 0.5 + 0.5 * np.sin(np.linspace(0, 4 * np.pi, n_times))[:, None]
    return np.where(base * season > 0.55, 1.0e-6 * base, 0.0)


def _geometry(quiet=True, **kw):
    top, conn, centres, area = _valley()
    args = dict(
        topography=top,
        face_node_connectivity=conn,
        cell_centroids=centres,
        cell_area_m2=area,
        mean_recharge_m_s=1e-9,
        tau_specific_ratio=1.0,
    )
    if "heads" not in kw:
        args["observed"] = _axis_map()
    args.update(kw)
    with warnings.catch_warnings():
        if quiet:
            warnings.simplefilter("ignore")
        return N.build_network_geometry(**args)


def _same(actual, expected):
    """Equal as floats, NaN written as None in the expected tables."""
    if expected is None:
        return bool(np.isnan(actual))
    return actual == expected


def _components_equal(actual, expected):
    assert set(actual) == set(expected)
    wrong = {k: (actual[k], v) for k, v in expected.items() if not _same(actual[k], v)}
    assert not wrong


@pytest.fixture(scope="module")
def release():
    return np.asarray(EXPECTED["release"])


# The cost and the geometry.


@pytest.mark.parametrize("case", ["plain", "sparse", "empty"])
def test_cost_equals_the_v2(case, release):
    row = EXPECTED["cost"][case]
    recharge = {"plain": 1e-9, "sparse": 2e-9, "empty": 1.0}[case]
    geometry = _geometry(mean_recharge_m_s=recharge)
    simulated = N.build_simulated_network(
        release, threshold_m3_s=geometry.threshold_m3_s, metric=geometry.metric
    )
    scored = N.score_on_geometry(simulated, geometry)
    by_area = N.score_on_geometry(simulated, geometry, weighting="area", validity_length_m=25.0)
    _components_equal(scored.components, row["components"])
    _components_equal(by_area.components, row["area_components"])
    assert scored.signed_gap == row["gap"]
    assert scored.status == row["status"]
    assert N.weighted_pair(scored, 0.5) == row["pair"]
    diagnostics = N.geometry_diagnostics(geometry)
    assert set(diagnostics) == set(row["diag"])
    assert all(_same(diagnostics[k], v) for k, v in row["diag"].items())
    assert geometry.outlet == row["outlet"]
    assert np.flatnonzero(geometry.catchment).tolist() == row["catchment"]
    assert geometry.h_obs_m == row["h_obs"]
    assert geometry.saturation_cap_m == row["cap"]
    assert np.flatnonzero(simulated.network).tolist() == row["net"]
    assert np.flatnonzero(simulated.seepage).tolist() == row["seep"]
    if row["cont"] is not None:
        assert simulated.continuity == row["cont"]


def test_empty_network_gives_the_negative_cap(release):
    geometry = _geometry(mean_recharge_m_s=1.0)
    simulated = N.build_simulated_network(
        release, threshold_m3_s=geometry.threshold_m3_s, metric=geometry.metric
    )
    scored = N.score_on_geometry(simulated, geometry)
    assert scored.status == "empty_network"
    assert scored.signed_gap == -geometry.saturation_cap_m
    assert np.isnan(scored.components["D_so"])
    assert np.isnan(simulated.continuity)
    pair = N.weighted_pair(scored)
    assert pair[0] - pair[1] == scored.signed_gap


def test_lake_cells_leave_both_supports_and_join_the_target(release):
    row = EXPECTED["lake"]
    lake = np.zeros(N_ROWS * N_COLS, dtype=bool)
    lake[[_cell(6, 2), _cell(6, 3)]] = True
    geometry = _geometry(excluded=lake, delineated_outlet_xy=(35.0, 85.0))
    simulated = N.build_simulated_network(
        release, threshold_m3_s=geometry.threshold_m3_s, metric=geometry.metric
    )
    scored = N.score_on_geometry(simulated, geometry)
    _components_equal(scored.components, row["components"])
    assert geometry.outlet == row["outlet"]
    assert np.flatnonzero(geometry.catchment).tolist() == row["catchment"]
    raw = geometry.distance_to_observed_raw
    assert [None if not np.isfinite(v) else float(v) for v in raw] == row["raw"]
    assert not N.scored_cells(geometry)[lake].any()
    assert N.share_outside(geometry.observed, simulated.network, geometry) <= 1.0


def test_simulated_network_properties(release):
    geometry = _geometry()
    threshold = geometry.threshold_m3_s
    metric = geometry.metric
    # strict threshold: a release equal to its threshold is not a stream
    equal = N.build_simulated_network(threshold.copy(), threshold_m3_s=threshold, metric=metric)
    assert not equal.seepage.any()
    above = N.build_simulated_network(
        np.nextafter(threshold, np.inf), threshold_m3_s=threshold, metric=metric
    )
    assert above.seepage.all() or above.seepage.sum() == metric.graph.active.sum()
    # a stack is read at its last row
    stack = np.vstack([release * 0.0, release])
    last = N.build_simulated_network(stack, threshold_m3_s=threshold, metric=metric)
    one = N.build_simulated_network(release, threshold_m3_s=threshold, metric=metric)
    assert np.array_equal(last.network, one.network)
    # the closure holds its mask and follows the receivers
    assert np.all(one.network[one.seepage])
    closure = N.downstream_closure(metric, one.seepage)
    receiver = metric.graph.downstream
    wet = np.flatnonzero(closure)
    assert all(receiver[c] < 0 or closure[receiver[c]] for c in wet)
    assert N.specific_seepage_threshold(np.array([1.0, 4.0]), 2e-9, ratio=0.5).tolist() == [
        1e-9,
        4e-9,
    ]


def test_validity_length_and_spacing():
    rows = [
        N.resolve_validity_length(h_obs_m=10.0),
        N.resolve_validity_length(h_obs_m=10.0, accuracy_m=30.0),
        N.resolve_validity_length(h_obs_m=10.0, accuracy_m=5.0),
        N.resolve_validity_length(h_obs_m=10.0, declared_m=7.0),
    ]
    assert [[v.length_m, v.provenance, v.code] for v in rows] == EXPECTED["validity"]
    _, conn, centres, _ = _valley()
    assert N.neighbour_spacing_m(centres, conn) == EXPECTED["spacing"]
    assert N.neighbour_spacing_m(centres, conn, touching=_axis_map()) == EXPECTED["spacing_touch"]
    assert (
        N.observed_cell_size_m(
            centres, conn, observed=_axis_map(), catchment=np.ones(centres.shape[0], bool)
        )
        == EXPECTED["spacing_touch"]
    )


def test_open_water_mask():
    assert N.open_water_mask(None, 5) is None
    assert N.open_water_mask([-1, 9], 5) is None
    assert N.open_water_mask([4, 1, 1, 7], 5).tolist() == [False, True, False, False, True]


# Flowing cells and the extent masks.


@pytest.mark.parametrize(
    ("label", "options"),
    [
        ("geo", {}),
        ("abs", {"visible_discharge_m3_s": 3e-6}),
        ("share", {"outlet_share": 0.05}),
    ],
)
def test_flowing_cells_equal_the_v2(label, options):
    geometry = _geometry()
    row = EXPECTED["flowing"][label]
    state = E.flowing_cells(
        _release_stack(),
        threshold_m3_s=geometry.threshold_m3_s,
        metric=geometry.metric,
        outlet=geometry.outlet if label == "share" else None,
        **options,
    )
    assert state.flowing.sum(axis=1).tolist() == row["flowing"]
    assert state.seepage.sum(axis=1).tolist() == row["seep"]
    assert np.flatnonzero(state.flowing[-1]).tolist() == row["last"]
    assert not (state.seepage & ~state.flowing).any()


def test_extent_counts_and_masks_equal_the_v2():
    row = EXPECTED["extent"]
    geometry = _geometry()
    edges = np.arange("2001-01", "2003-01", dtype="datetime64[M]").astype("datetime64[ns]")
    edges = np.append(edges, np.datetime64("2003-01-01", "ns"))
    years = E.calendar_years(edges)
    assert list(years.years) == row["years"]
    counts = E.yearly_flow_counts(
        _release_stack(),
        years=years,
        threshold_m3_s=geometry.threshold_m3_s,
        metric=geometry.metric,
        chunk_elements=7 * 9 * 5,
    )
    assert counts.flowing.tolist() == row["flowing"]
    assert counts.seepage.tolist() == row["seepage"]
    with pytest.warns(UserWarning, match="2 complete year"):
        masks = E.extent_masks(
            counts, maximal_flowing_steps=4, minimal_dry_steps=7, year_quorum=0.5
        )
    for name, expected in row["masks"].items():
        assert np.flatnonzero(getattr(masks, name)).tolist() == expected
    assert [np.flatnonzero(r).tolist() for r in masks.yearly_maximal] == row["yearly_max"]
    assert masks.n_years_required == row["required"]
    assert not (masks.minimal & ~masks.maximal).any()
    network = E.extent_network(masks, "maximal", threshold_m3_s=geometry.threshold_m3_s, year=2002)
    assert np.flatnonzero(network.network).tolist() == row["net_2002"]


@pytest.mark.parametrize(
    ("name", "window"),
    [
        ("partial", None),
        ("window", ("2002-01-01", "2002-12-31")),
        ("window_open_end", ("2002-01-01", None)),
        ("window_short_end", (None, "2002-06-30")),
    ],
)
def test_calendar_years_equal_the_v2(name, window):
    edges = np.append(
        np.arange("2000-07", "2004-03", dtype="datetime64[M]"), np.datetime64("2004-03")
    )
    found = E.calendar_years(edges.astype("datetime64[ns]"), window=window)
    row = EXPECTED["calendars"][name]
    assert list(found.years) == row["years"]
    assert list(found.incomplete) == row["incomplete"]
    assert list(found.outside_window) == row["outside"]
    assert found.n_steps.tolist() == row["n"]


def test_calendar_with_one_edge_holds_no_year():
    found = E.calendar_years(["2000-01-01"])
    assert found.years == () and found.incomplete == ()


def test_step_rules_equal_the_v2():
    rows = EXPECTED["steps"]
    cases = [(None, 30.0), (45.0, 30.4375), (1.0, 30.0), (30.4375, 30.4375), (0.0, 7.0)]
    assert [E.flowing_steps(d, s) for d, s in cases] == rows["flowing"]
    assert [E.dry_steps(d, s) for d, s in cases] == rows["dry"]
    parsed = [E.parse_extent_duration(v) for v in ["30 d", "1 month", "2 weeks", "1 year", None]]
    assert parsed[:4] == pytest.approx(rows["parse"][:4], rel=1e-12)
    assert parsed[4] is None
    quorums = [(1, 0.5), (3, 0.5), (4, 0.5), (5, 0.6), (10, 1.0)]
    assert [E.quorum_count(n, q) for n, q in quorums] == rows["quorum"]
    problem_cases = [
        ([12, 12], 2, 3),
        ([12, 11], 12, 0),
        ([], 1, 1),
        ([12], 0, -1),
        ([12], 6, 8),
    ]
    got = [
        E.extent_step_problems(n, maximal_flowing_steps=a, minimal_dry_steps=b)
        for n, a, b in problem_cases
    ]
    assert got == rows["problems"]


# The heads rule.


def _candidates():
    return N.HeadCandidates(
        head_xy=np.array([[33.0, 60.0], [10.0, 20.0], [1000.0, 1000.0]]),
        reach_end_xy=np.array([[35.0, 85.0], [12.0, 30.0], [1.0, 1.0]]),
        map_points_xy=np.array([[35.0, y] for y in range(10, 90, 10)]),
        forced_cells=np.array([0, 0, -3, 9999]),
    )


def test_heads_trace_equals_the_v2():
    row = EXPECTED["heads"]
    candidates = _candidates()
    assert candidates.forced_cells.tolist() == row["cand_forced"]
    settings = N.HeadsSettings(snap_radius_m=15.0, min_drained_area_m2=200.0)
    with pytest.warns(UserWarning, match="1 of 3 head"):
        geometry = _geometry(quiet=False, heads=(candidates, settings))
    trace = geometry.heads
    assert np.flatnonzero(trace.traced).tolist() == row["traced"]
    assert trace.head_cell.tolist() == row["head_cell"]
    snap = [None if np.isnan(v) else float(v) for v in trace.snap_distance_m]
    assert snap == row["snap"]
    assert trace.forced_cell.tolist() == row["forced"]
    assert trace.near_map_share == row["near"]
    assert trace.n_lost == row["lost"]
    indices = N.head_indices(trace)
    assert all(_same(indices[k], v) for k, v in row["idx"].items())
    assert geometry.h_obs_m == row["h_obs"]
    assert np.array_equal(geometry.observed, trace.traced)


def test_concat_candidates_keeps_one_head_per_source():
    row = EXPECTED["concat"]
    other = N.HeadCandidates(
        head_xy=np.array([[33.0, 60.0], [50.0, 50.0]]),
        reach_end_xy=np.array([[1.0, 1.0], [2.0, 2.0]]),
        map_points_xy=np.array([[1.0, 2.0]]),
        forced_cells=np.array([5]),
        n_cut_ends=2,
    )
    both = N.concat_candidates(_candidates(), other)
    assert both.head_xy.tolist() == row["head"]
    assert both.reach_end_xy.tolist() == row["end"]
    assert both.forced_cells.tolist() == row["forced"]
    assert both.n_cut_ends == row["cut"]
    assert both.map_points_xy.shape[0] == row["pts"]


# Refusals: one input per row.


def _stack_error(fn):
    with pytest.raises(TerrainError) as caught:
        fn()
    return caught.value


def _metric():
    return _geometry().metric


def _edges_year():
    return np.arange("2001-01", "2003-01", dtype="datetime64[M]").astype("datetime64[ns]")


REFUSALS = [
    (
        "negative ratio",
        lambda: N.specific_seepage_threshold(np.ones(2), 1e-9, ratio=-1.0),
        "E1003",
        "must not be negative",
    ),
    (
        "negative recharge",
        lambda: N.specific_seepage_threshold(np.ones(2), -1.0, ratio=1.0),
        "E1003",
        "finite and not negative",
    ),
    (
        "mask size",
        lambda: N.downstream_closure(_metric(), np.zeros(3, bool)),
        "E1003",
        "the mask holds 3 cells",
    ),
    (
        "flux size",
        lambda: N.build_simulated_network(
            np.zeros(5), threshold_m3_s=np.zeros(63), metric=_metric()
        ),
        "E1003",
        "release_flux holds 5 cells",
    ),
    (
        "flux rank",
        lambda: N.build_simulated_network(
            np.zeros((2, 2, 2)), threshold_m3_s=np.zeros(63), metric=_metric()
        ),
        "E1003",
        "expected (n_cells,)",
    ),
    (
        "threshold size",
        lambda: N.build_simulated_network(
            np.zeros(63), threshold_m3_s=np.zeros(4), metric=_metric()
        ),
        "E1003",
        "the threshold holds 4 cells",
    ),
    (
        "both visible flows",
        lambda: E.flowing_cells(
            np.zeros(63),
            threshold_m3_s=np.zeros(63),
            metric=_metric(),
            visible_discharge_m3_s=1.0,
            outlet_share=0.1,
        ),
        "E1003",
        "either a discharge or an outlet share",
    ),
    (
        "share above one",
        lambda: E.flowing_cells(
            np.zeros(63), threshold_m3_s=np.zeros(63), metric=_metric(), outlet_share=2.0
        ),
        "E1003",
        "at most 100%",
    ),
    (
        "share without outlet",
        lambda: E.flowing_cells(
            np.zeros(63), threshold_m3_s=np.zeros(63), metric=_metric(), outlet_share=0.1
        ),
        "E1003",
        "needs the outlet cell",
    ),
    (
        "bad window",
        lambda: E.calendar_years(_edges_year(), window=("2002-01-01", "2001-01-01")),
        "E1003",
        "is after its end",
    ),
    (
        "window not a date",
        lambda: E.calendar_years(_edges_year(), window=("soon", None)),
        "E1003",
        "is not a date",
    ),
    (
        "bounds not increasing",
        lambda: E.calendar_years(np.array(["2001-02-01", "2001-01-01"], dtype="datetime64[ns]")),
        "E1003",
        "must increase strictly",
    ),
    ("bare duration", lambda: E.parse_extent_duration("30"), "E1003", "has no unit"),
    ("duration not text", lambda: E.parse_extent_duration(30), "E1003", "is not a duration"),
    ("negative duration", lambda: E.parse_extent_duration("-2 d"), "E1003", "must not be negative"),
    ("zero step", lambda: E.flowing_steps(3.0, 0.0), "E1003", "must be positive"),
    ("quorum range", lambda: E.quorum_count(3, 0.0), "E1003", "must lie in (0, 1]"),
    ("quorum without years", lambda: E.quorum_count(0, 0.5), "E1003", "at least one scored year"),
    (
        "bound name",
        lambda: E.extent_network(_masks(), "middle", threshold_m3_s=np.zeros(63)),
        "E1003",
        "'minimal' or 'maximal'",
    ),
    (
        "rules unreadable",
        lambda: E.extent_masks(_counts(n=12), maximal_flowing_steps=13, minimal_dry_steps=0),
        "E1002",
        "exceeds the 12 timestep(s)",
    ),
    (
        "both maps",
        lambda: N.build_network_geometry(
            **_geometry_args(
                observed=_axis_map(), heads=(_candidates(), N.HeadsSettings(15.0, 200.0))
            )
        ),
        "E1003",
        "exactly one of 'observed'",
    ),
    (
        "no map",
        lambda: N.build_network_geometry(**_geometry_args(observed=None)),
        "E1003",
        "exactly one of 'observed'",
    ),
    (
        "map off the domain",
        lambda: N.build_network_geometry(**_geometry_args(observed=np.zeros(63, bool))),
        "E1002",
        "projects onto no active cell",
    ),
    (
        "empty catchment polygon",
        lambda: N.build_network_geometry(
            **_geometry_args(observed=_axis_map(), delineated_catchment=np.zeros(63, bool))
        ),
        "E1002",
        "projects onto no active cell",
    ),
    (
        "no free end",
        lambda: _heads_geometry(
            N.HeadCandidates(np.empty((0, 2)), np.empty((0, 2)), np.empty((0, 2)))
        ),
        "E1002",
        "holds no free end on an active cell",
    ),
    ("every head lost", lambda: _heads_geometry(_far_candidates()), "E1002", "head(s) is lost"),
    (
        "heads pair shape",
        lambda: N.HeadCandidates(np.zeros((2, 2)), np.zeros((3, 2)), np.empty((0, 2))),
        "E1003",
        "must pair row for row",
    ),
    (
        "heads not points",
        lambda: N.HeadCandidates(np.zeros((2, 3)), np.zeros((2, 3)), np.empty((0, 2))),
        "E1003",
        "expected (n, 2)",
    ),
    (
        "forced not flat",
        lambda: N.HeadCandidates(
            np.empty((0, 2)), np.empty((0, 2)), np.empty((0, 2)), forced_cells=np.zeros((2, 2))
        ),
        "E1003",
        "expected one dimension",
    ),
]


def _geometry_args(**kw):
    top, conn, centres, area = _valley()
    args = dict(
        topography=top,
        face_node_connectivity=conn,
        cell_centroids=centres,
        cell_area_m2=area,
        mean_recharge_m_s=1e-9,
        tau_specific_ratio=1.0,
    )
    args.update(kw)
    return args


def _heads_geometry(candidates):
    return N.build_network_geometry(
        **_geometry_args(heads=(candidates, N.HeadsSettings(15.0, 200.0)))
    )


def _far_candidates():
    return N.HeadCandidates(
        head_xy=np.array([[1000.0, 1000.0]]),
        reach_end_xy=np.array([[1000.0, 1000.0]]),
        map_points_xy=np.empty((0, 2)),
    )


def _counts(n):
    return E.YearlyFlowCounts(
        years=(2001,),
        n_steps=np.array([n]),
        flowing=np.zeros((1, 63), dtype=np.int32),
        seepage=np.zeros((1, 63), dtype=np.int32),
    )


def _masks():
    flat = np.zeros(63, bool)
    return E.ExtentMasks(
        (2001,), 1, flat, flat, flat, flat, flat[None], flat[None], flat[None], flat[None]
    )


@pytest.mark.filterwarnings("ignore::UserWarning")
@pytest.mark.parametrize(
    ("label", "call", "code", "fragment"), REFUSALS, ids=[row[0] for row in REFUSALS]
)
def test_refusals(label, call, code, fragment):
    error = _stack_error(call)
    assert error.code == code
    text = str(error)
    assert text.startswith(f"HMPY.{code}: ")
    assert "\n" not in text
    assert fragment in text


def test_empty_support_names_the_three_intersections():
    geometry = _geometry()
    simulated = N.SimulatedNetwork(
        seepage=np.zeros(63, bool), network=np.zeros(63, bool), threshold_m3_s=np.zeros(63)
    )
    nowhere = np.zeros(63, bool)
    nowhere[0] = True
    with pytest.raises(
        TerrainError, match=r"holds no cell inside the catchment \(1 mapped on the mesh"
    ):
        N.seepage_distance_cost(
            simulated=simulated,
            observed=nowhere,
            outlet=geometry.outlet,
            catchment=geometry.catchment & ~nowhere,
            metric=geometry.metric,
            distance_to_observed=geometry.distance_to_observed,
            distance_to_observed_raw=geometry.distance_to_observed_raw,
            cell_area_m2=geometry.cell_area_m2,
            length_scale_m=10.0,
            saturation_cap_m=100.0,
        )


# The oracle: the v2 runs of the network calibration, rebuilt from their snapshots.

ORACLE = Path(
    "/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21/oracle/cases/projects"
)
ORACLE_KEYS = [
    "val_calibration_network/0001",
    "val_calibration_network/twin_network_truth",
    "example_00/aber_example_00",
    "demo_frozen/demo",
]


def _oracle_inputs(path):
    fields = np.load(path / "fields.npz")
    mesh = np.load(path / "mesh.npz")
    release = np.maximum(-fields["budget|drain"].reshape(-1, fields["budget|drain"].shape[-1]), 0.0)
    connectivity = fields["mesh|face_node_connectivity"].astype(np.int64)
    vertices = mesh["vertices"]
    area = np.empty(connectivity.shape[0])
    for i, row in enumerate(connectivity):
        xy = vertices[row[row >= 0]][:, :2]
        x, y = xy[:, 0], xy[:, 1]
        area[i] = 0.5 * abs(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))
    top = fields["mesh|topography"].astype(float)
    channel = fields["mesh|descent_channel"].astype(bool)
    observed = channel if channel.any() else top <= np.quantile(top, 0.15)
    positive = release[release > 0]
    recharge = float(np.median(positive) / np.median(area))
    low = int(np.argmin(top))
    return dict(
        release=release,
        top=top,
        connectivity=connectivity,
        centres=mesh["centers"],
        area=area,
        observed=observed,
        recharge=recharge,
        outlet=tuple(mesh["centers"][low]),
    )


@pytest.mark.parametrize("key", ORACLE_KEYS)
def test_criterion_equals_the_v2_on_an_oracle_run(key):
    path = ORACLE / key
    if not (path / "fields.npz").exists():
        pytest.skip("the oracle snapshot is missing")
    x = _oracle_inputs(path)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        geometry = N.build_network_geometry(
            topography=x["top"],
            face_node_connectivity=x["connectivity"],
            cell_centroids=x["centres"],
            cell_area_m2=x["area"],
            mean_recharge_m_s=x["recharge"],
            tau_specific_ratio=1.0,
            observed=x["observed"],
            delineated_outlet_xy=x["outlet"],
        )
    simulated = N.build_simulated_network(
        x["release"], threshold_m3_s=geometry.threshold_m3_s, metric=geometry.metric
    )
    scored = N.score_on_geometry(simulated, geometry)
    row = EXPECTED["oracle"][key]
    assert scored.status == row["status"]
    assert simulated.n_network == row["nnet"]
    assert simulated.n_seepage == row["nseep"]
    for name, expected in row["comp"].items():
        assert _same(scored.components[name], expected), name
