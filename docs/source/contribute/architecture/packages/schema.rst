Package: schema
===============

.. include:: ../../../../../hydromodpy/schema/README.md
   :parser: myst_parser.sphinx_
   :start-line: 1

Modules
-------

.. hmp-module-table:: schema

Inside the package
------------------

``results/record/manifest.py`` extends the seal of ``seal.py`` for a run, because the
blocks of a run are types of ``results`` and ``schema`` has no edge towards it. The same
rule shapes the folder of published files. ``results/`` holds package data, and its
``__init__.py`` reads and writes the files and imports no model. The caller pairs a file
with its model.

The files of ``results/`` are the JSON Schemas of the stored formats, one
``<name>.<version>.json`` per document that a run, a session, a plan or a publication
writes, and the one that ``hmp calibrate --format json`` prints. A reader outside Python
validates a document against them without importing anything. They are generated from the
Pydantic models with ``model_json_schema()``, and
``tests/unit/schema/test_results_schemas_match_models.py`` refuses a committed file that
its model no longer reproduces. Run as a script, it writes them again. The plan is
``plan.v2.json``, because a plan keeps its cases in ``cases.csv``.
