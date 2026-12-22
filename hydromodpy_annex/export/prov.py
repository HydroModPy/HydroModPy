"""W3C PROV-O JSON-LD of a run: what it was made of, by whom, and what came out of it.

    hmp export <run> run --format prov    # writes <run>/exports/<run>.jsonld

The document follows PROV-O (https://www.w3.org/TR/prov-o/): every input file is a
prov:Entity the solve activity `prov:used`, with its digest and its licence; every run
the run starts from is a prov:Entity it was derived from; the results of the run are
prov:Entities the activity generated, with the sha256 of the seal; the solve is a
prov:Activity with its dates, its solver binaries and the version of HydroModPy; and
the author of the study is the prov:Agent the activity was associated with. Input
paths stay relative to the project, so no path of the machine is written.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any

from hydromodpy.io import atomic_write_text, canonical_json
from hydromodpy.runs.formats import Format, WriteContext, path_of
from hydromodpy.runs.run import Run
from hydromodpy_annex.export.stac import seal_of, study_of

CONTEXT = {
    "prov": "http://www.w3.org/ns/prov#",
    "schema": "http://schema.org/",
    "hydromodpy": "https://docs.hydromodpy.fr/schema#",
}
"""The JSON-LD context of the document."""

ACTIVITY_ID = "#activity/solve"
"""The id of the solve activity in the graph."""


def _input_entity(index: int, row: dict) -> dict[str, Any]:
    """One input file as a prov:Entity; an input outside the project is named by its
    file name only, never by its absolute place on the machine."""
    path = row.get("path")
    name = PurePosixPath(path).name if path and PurePosixPath(path).is_absolute() else path
    entity = {
        "@id": f"#input/{index}",
        "@type": "prov:Entity",
        "name": name,
        "sha256": row.get("sha256"),
        "license": row.get("license"),
    }
    return {key: value for key, value in entity.items() if value is not None}


def document_of(run: Run) -> dict[str, Any]:
    """The PROV-O JSON-LD document of a run, as a dict ready to serialize."""
    provenance = run.provenance()
    outcome = run.outcome()
    study = study_of(run)

    inputs = [_input_entity(i, row) for i, row in enumerate(provenance.get("inputs", []))]
    parents = [
        {
            "@id": f"#parent/{row.get('run_id') or index}",
            "@type": "prov:Entity",
            "name": row.get("run"),
            "hydromodpy:seal": row.get("seal"),
        }
        for index, row in enumerate(provenance.get("parents", []))
    ]
    results = [
        {
            "@id": f"#result/{name}",
            "@type": "prov:Entity",
            "name": name,
            "sha256": info["sha256"],
            "prov:wasGeneratedBy": {"@id": ACTIVITY_ID},
        }
        for name, info in sorted(seal_of(run).items())
        if name == "fields.zarr" or name.startswith("tables/")
    ]
    version = provenance.get("hydromodpy", {}).get("version")
    agents = [
        {
            "@id": "#agent/hydromodpy",
            "@type": "prov:SoftwareAgent",
            "name": "HydroModPy",
            "softwareVersion": version,
        }
    ]
    if study.creators:
        agents.append(
            {
                "@id": "#agent/author",
                "@type": "prov:Person",
                "name": ", ".join(study.creators),
            }
        )
    activity = {
        "@id": ACTIVITY_ID,
        "@type": "prov:Activity",
        "name": f"solve of {run.name}",
        "prov:startedAtTime": outcome.get("started_at"),
        "prov:endedAtTime": outcome.get("ended_at"),
        "prov:used": [{"@id": entity["@id"]} for entity in inputs],
        "prov:wasAssociatedWith": [{"@id": agent["@id"]} for agent in agents],
        "hydromodpy:version": version,
        "hydromodpy:binaries": provenance.get("binaries") or {},
    }
    run_entity = {
        "@id": "#entity/run",
        "@type": "prov:Entity",
        "name": run.name,
        "hydromodpy:runId": run.run_id,
        "hydromodpy:solutionKey": provenance.get("solution_key"),
        "prov:wasGeneratedBy": {"@id": ACTIVITY_ID},
        "prov:wasDerivedFrom": [{"@id": parent["@id"]} for parent in parents],
    }
    graph = [activity, run_entity, *inputs, *parents, *results, *agents]
    return {"@context": CONTEXT, "@graph": graph}


def write_prov(ctx: WriteContext) -> list[Path]:
    """Write the PROV-O document of the run at the place of the request."""
    out = path_of(ctx)
    atomic_write_text(out, canonical_json(document_of(ctx.run), indent=2) + "\n")
    return [out]


PROV = Format(
    ".jsonld",
    ("run",),
    "many",
    (),
    False,
    write_prov,
    'The PROV-O lineage of the run itself, for `variable = "run"`.',
)
"""The PROV format, served by the entry point `prov` of `hydromodpy.export.format`."""
