# HydroModPy examples

Fourteen examples under `projects/`. Each folder holds a `project.toml`, the Python
scripts that play it step by step, and a `README.md` that says what it shows and what
one sees in the run. The examples share the inputs of `data/`, named by a relative path;
the ones that read a public service (example 12) download into the cache of the
library, never into the repository.

| # | Folder | Question | Regime | Time |
|---|---|---|---|---|
| 00 | [00_quick_test_of_wide_hydromodpy_capabilities](projects/00_quick_test_of_wide_hydromodpy_capabilities/) | a quick tour on the Aber catchment: wells, particles, figures | monthly transient 2017 + PRT | ~1 min |
| 01 | [01_simplified_example_presented_in_the_paper](projects/01_simplified_example_presented_in_the_paper/) | the case of the paper: Canut, five layers, K and Sy falling with depth | steady + PRT | ~3 min |
| 02 | [02_basic_features_and_overview_of_possibilities](projects/02_basic_features_and_overview_of_possibilities/) | a conceptual relief: recharge per cell, base under the sea, K by depth | steady + PRT | ~1 min |
| 03 | [03_hydrographic_network_in_steady_state](projects/03_hydrographic_network_in_steady_state/) | the stream network a water table feeds, on the Canut | steady | ~1 min |
| 04 | [04_streamflow_intermittence_in_transient](projects/04_streamflow_intermittence_in_transient/) | the seepage network of the Nançon through the seasons | monthly transient 2000-2002 | ~1.5 min |
| 05 | [05_piezometry_in_a_heterogeneous_coastal_aquifer](projects/05_piezometry_in_a_heterogeneous_coastal_aquifer/) | Gouville: a coastal strip in two zones of K, the sea, a piezometer | daily transient 2016 | ~40 s |
| 06 | [06_particle_tracking_and_residence_times](projects/06_particle_tracking_and_residence_times/) | Lasset: where the seepage water comes from, how old it is | steady + PRT | ~40 s |
| 07 | [07_analytical_solution_for_streamflow_recession](projects/07_analytical_solution_for_streamflow_recession/) | a hillslope recession against the Boussinesq solution | daily transient 2000-2002 | ~15 s |
| 08 | [08_exponential_distribution_of_residence_times](projects/08_exponential_distribution_of_residence_times/) | travel times against the exponential law of a well-mixed store | steady + PRT | ~10 s |
| 09 | [09_transport_model_for_an_agricultural_catchment](projects/09_transport_model_for_an_agricultural_catchment/) | nitrate through the Kervidy headwater, MODFLOW 6 GWT | weekly transient 2003 + GWT | ~45 min |
| 10 | [10_coupling_with_land_surface_model_pyhelp](projects/10_coupling_with_land_surface_model_pyhelp/) | Urse: the recharge computed by a land surface model | daily steady 2021-2023 + calibration | ~50 s |
| 11 | [11_run_from_scratch_without_plots](projects/11_run_from_scratch_without_plots/) | a run that writes files and draws nothing | steady + PRT | ~40 s |
| 12 | [12_four_catchments_in_one_project](projects/12_four_catchments_in_one_project/) | four catchments from a table in one project, every input from an API | monthly transient 2015-2020, one run per catchment, a calibration of each | ~5 min, plus the calibration |
| 13 | [13_calibration_on_the_streams_then_the_discharge](projects/13_calibration_on_the_streams_then_the_discharge/) | K on the mapped streams, then Sy on the discharge, on the Nançon | steady then monthly transient 2000-2002, calibration in two phases | ~2 min |

## Run one

From its folder:

```bash
hmp check project.toml
hmp run project.toml        # a [sites] project, example 12, is played by `hmp campaign`, see its README
python py1_run_and_plot.py  # the script of the folder, played cell by cell or whole
```

A run writes under `runs/` of the folder and computes nothing when it is run again with
the same project. `hmp status`, `hmp show <run>`, `hmp figure <run>` and `hmp report
<run>` read what is there. The binaries of the solvers come from `hmp install-binaries`;
their folder is `HMP_BIN`, and the cache of the library is `HMP_CACHE_DIR`.

## Get the examples of a release

After `pip install hydromodpy` there is no `examples/` folder: the examples come from
the archive of the release, unpacked once into the cache. `HMP_EXAMPLES_SOURCE` names
another source, a checkout of the repository for instance:

```bash
HMP_EXAMPLES_SOURCE=/path/to/the/checkout hmp example
```

```bash
hmp example                                              # list them, with their titles
hmp example 04_streamflow_intermittence_in_transient     # what one holds, file by file
hmp init my_projects --example 04_streamflow_intermittence_in_transient
```

The name of an example is its folder name. `hmp init` copies the files of `examples/data/` that the
example names into its own `data/` folder and writes their new paths in `project.toml` and the scripts.
