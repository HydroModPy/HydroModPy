"""The project: one section per step of a run, each read by the options class of that step.

Nothing is defined here but the list of the sections. `project_class` gathers them once, since
[solver] and [transport] list the solvers that are installed.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from typing import Any

from pydantic import Field, PrivateAttr, create_model
from pydantic.json_schema import GenerateJsonSchema

from hydromodpy.calibration.options import CalibrationOptions
from hydromodpy.call import Call, require_path
from hydromodpy.data.options import data_class
from hydromodpy.mesh import MeshOptions
from hydromodpy.model import ModelOptions
from hydromodpy.options import FolderName, Options
from hydromodpy.runs.export import ExportOptions
from hydromodpy.runs.options import RunOptions
from hydromodpy.runs.zarr_store import Study
from hydromodpy.screen import display
from hydromodpy.solvers import DEFAULT_SOLVER, known_solvers, options_class
from hydromodpy.terrain.site import SiteOptions

from .figures import FiguresOptions
from .sites import SitesOptions


@dataclass(frozen=True)
class Document:
    """The tables of a project once its files are laid over one another, and who wrote each key."""

    root: Path  # the folder of the project file, every relative path is read from it
    values: Mapping[str, Any]
    origins: Mapping[tuple[str, ...], str]  # path of a key -> file, overlay or --set


class ProjectBase(Options):
    """A whole project."""

    _document: Document | None = PrivateAttr(None)

    @classmethod
    def expand(cls, value: Any) -> Any:
        """A [solver] table that names no solver sets the options of the default one."""
        if isinstance(value, dict) and isinstance(value.get("solver"), dict):
            return value | {"solver": {"name": DEFAULT_SOLVER} | value["solver"]}
        return value

    @property
    def document(self) -> Document | None:
        """The files the project was read from, None for a project built in a script."""
        return self._document

    def placed(self, document: Document) -> ProjectBase:
        """This project, which was read from `document`."""
        self._document = document
        return self

    @property
    def root(self) -> Path:
        """The folder the relative paths are read from: the one of the file, else the current one."""
        return self._document.root if self._document is not None else Path.cwd()

    def call(self, given: Call | None = None, *, show: bool = False) -> Call:
        """What a run of this project may touch: `given`, or everything, with its data folder.

        [data] folder is read here and nowhere else. A call that names another data root than the
        project folder keeps it, so `--data-root` wins. `show` adds the display of `screen.py`.
        """
        call = given or Call.local(self.root)
        if show and not call.listeners:
            call = replace(call, listeners=(display(),))
        if self.data.folder is None or call.data_root != call.root:
            return call
        folder = (self.root / self.data.folder.expanduser()).resolve()
        require_path(call.bounds, folder, "[data] folder")
        return replace(call, data_root=folder)


@cache
def project_class() -> type[ProjectBase]:
    """The class of a whole project."""
    return create_model(
        "Project",
        __base__=ProjectBase,
        __doc__="A whole project.",
        study=(Study, Field(default_factory=Study, description="Who did the study, and why.")),
        run=(RunOptions, Field(default_factory=RunOptions, description="Name, time, outputs.")),
        site=(SiteOptions, Field(description="Where the catchment is.")),
        data=(data_class(), Field(default_factory=data_class(), description="Records and maps.")),
        mesh=(MeshOptions, Field(default_factory=MeshOptions, description="Cells of the model.")),
        model=(ModelOptions, Field(default_factory=ModelOptions, description="The aquifer.")),
        solver=(
            options_class("flow"),
            Field(
                default_factory=known_solvers()[DEFAULT_SOLVER].Options, description="Flow solver."
            ),
        ),
        transport=(
            dict[FolderName, options_class("transport")],
            Field(default_factory=dict, description="Solutes and particles carried by the flow."),
        ),
        calibration=(CalibrationOptions | None, Field(None, description="Parameters to fit.")),
        figures=(
            FiguresOptions,
            Field(default_factory=FiguresOptions, description="Figures drawn at the end."),
        ),
        export=(
            list[ExportOptions],
            Field(default_factory=list, description="Files written at the end of the run."),
        ),
        sites=(
            SitesOptions | None,
            Field(None, description="Many catchments played with this project."),
        ),
    )


class _ProjectSchema(GenerateJsonSchema):
    """A table that leaves out the key saying its kind may fit several classes, so any of them does."""

    def tagged_union_schema(self, schema: Any) -> dict:
        written = super().tagged_union_schema(schema)
        written["anyOf"] = written.pop("oneOf")
        return written


def json_schema() -> dict:
    """The JSON schema of a project file, its short forms and its texts with a unit included."""
    return project_class().model_json_schema(schema_generator=_ProjectSchema)
