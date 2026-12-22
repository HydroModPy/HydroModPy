"""Look for the parameters that make a model look like what was measured.

    hmp.calibrate(hmp.config.load("project.toml"))                     # the [calibration] of a project

    K = calibration.Parameter(1e-7, 1e-3, scale="log")                 # any cost, any method
    found = calibration.search(cost, {"K": K}, method="scipy_nelder_mead")

    seeking = calibration.Search({"K": K}, "lhs", max_trials=20)       # by hand, trial by trial
    while not seeking.done:
        for trial in seeking.ask():
            seeking.tell(trial, cost(trial.values))
    found = seeking.result()

`method.py` says what a method is, `methods/` holds the ones that are there, `targets.py` the
measurements a model is compared with, `options.py` the words of [calibration].
"""

from .journal import Session, open_session
from .method import Answer, Ask, BudgetSpent, Method, Score, Trial
from .methods import METHODS
from .parameters import Parameter, Space
from .search import Result, Search, search

__all__ = [
    "METHODS",
    "Answer",
    "Ask",
    "BudgetSpent",
    "Method",
    "Parameter",
    "Result",
    "Score",
    "Search",
    "Session",
    "Space",
    "Trial",
    "open_session",
    "search",
]
