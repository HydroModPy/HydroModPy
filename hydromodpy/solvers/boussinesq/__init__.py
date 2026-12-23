"""The 2D Boussinesq equation in one layer of triangles, solved here without an outside program.

flow      the solver as `solve` calls it: the arrays of the Model, the periods, the results
balance   the balance of a cell, its Jacobian and the Newton solver
petsc     the same balance solved by PETSc, with four surface closures
"""
