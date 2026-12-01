"""Export the JSON Schemas published with the documentation.

``docs/source/_static/hydromodpy-schema.json`` is the schema an editor or a
frontend reads to check a configuration file. ``hydromodpy-request-schema.json``
beside it is the schema of a run request.
``tests/unit/docs/test_docs_config_consistency.py`` keeps both committed copies
equal to this export.

Usage::

    python -m tools.docs.schema_export
"""

from __future__ import annotations

import json
from pathlib import Path

from hydromodpy.config.hydromodpy_config import HydroModPyConfig
from hydromodpy.project.request import RunRequest
from hydromodpy.schema.config_schema import editor_schema

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_OUTPUT = REPO_ROOT / "docs" / "source" / "_static" / "hydromodpy-schema.json"
REQUEST_SCHEMA_OUTPUT = REPO_ROOT / "docs" / "source" / "_static" / "hydromodpy-request-schema.json"


def schema_text() -> str:
    """Return the editor JSON Schema 2020-12 of ``HydroModPyConfig`` as committed."""
    return json.dumps(editor_schema(HydroModPyConfig), indent=2) + "\n"


def request_schema_text() -> str:
    """Return the JSON Schema of ``RunRequest`` as committed."""
    return json.dumps(RunRequest.model_json_schema(), indent=2) + "\n"


def export_schema(output_path: Path | None = None) -> Path:
    """Write the editor JSON Schema of ``HydroModPyConfig`` and return its path."""
    target = output_path or SCHEMA_OUTPUT
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(schema_text(), encoding="utf-8")
    return target


def export_request_schema(output_path: Path | None = None) -> Path:
    """Write the JSON Schema of ``RunRequest`` and return its path."""
    target = output_path or REQUEST_SCHEMA_OUTPUT
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(request_schema_text(), encoding="utf-8")
    return target


if __name__ == "__main__":
    print(export_schema())
    print(export_request_schema())
