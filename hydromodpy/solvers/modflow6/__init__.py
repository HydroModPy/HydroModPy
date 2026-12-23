"""MODFLOW 6, through flopy and libmf6. One file per job, in the order a run meets them.

flow            the solver as `solve` calls it: build, run, read
packages        the Model written as input files, and the options
lakes_streams   the packages of the lakes, the reaches and the water they exchange
start           the state the run starts from, when it takes a run to find it
program         play the simulation, with libmf6 or with the mf6 program
library         the process that holds libmf6
results         the outputs: heads, mean flows of each period, lakes, reaches, balance
rerun           play a run again with a few numbers changed

solute          GWT, a solute in the water of a flow
particles       PRT, particles in the water of a flow
release         where and when the particles leave
follow          play a transport together with its flow
"""
