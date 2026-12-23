"""MODFLOW 6, through flopy and libmf6.

The flow, in the order a run meets the files:

flow                the solver as `solve` calls it: build, run, read
packages            the Model written as input files, and the options
lakes               the lakes (LAK)
streams             the rivers (SFR)
time_series         the files of the forcings that change in time (TS6), for these two
initial_state       the state the run starts from, when it takes a run to find it
run_modflow         play the simulation, with libmf6 or with the mf6 program
libmf6_process      the process that holds libmf6
results             the outputs: heads, mean flows of each period, lakes, reaches, balance
rerun               play a run again with a few numbers changed, for a calibration

What moves in the water of this flow:

solute              a solute (GWT)
particles           particles (PRT)
coupled_transport   play one of them together with its flow
"""
