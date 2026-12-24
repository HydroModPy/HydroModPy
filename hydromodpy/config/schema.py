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
from hydromodpy.errors import ConfigError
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
    """The tables of a project once its files are laid over one another, and who wrote each key.

    Parameters
    ----------
    root : Path
        Folder of the project file, every relative path is read from it.
    values : Mapping[str, Any]
        Tables of the project, once its files are laid over one another.
    origins : Mapping[tuple[str, ...], str]
        File, overlay or `--set` that wrote each key, by the path of the key.
    """

    root: Path  # the folder of the project file, every relative path is read from it
    values: Mapping[str, Any]
    origins: Mapping[tuple[str, ...], str]  # path of a key -> file, overlay or --set


class ProjectBase(Options):
    """A whole project."""

    _document: Document | None = PrivateAttr(None)

    @classmethod
    def expand(cls, value: Any) -> Any:
        """A [solver] table that names no solver sets the options of the default one.

        Parameters
        ----------
        value : Any
            Raw value of a project, as written before validation.

        Returns
        -------
        Any
            The value, with `DEFAULT_SOLVER` named in a [solver] table that names no solver.
        """
        if isinstance(value, dict) and isinstance(value.get("solver"), dict):
            return value | {"solver": {"name": DEFAULT_SOLVER} | value["solver"]}
        return value

    @property
    def document(self) -> Document | None:
        """The files the project was read from, None for a project built in a script."""
        return self._document

    def placed(self, document: Document) -> ProjectBase:
        """This project, which was read from `document`.

        Parameters
        ----------
        document : Document
            Tables and folder the project was read from.

        Returns
        -------
        ProjectBase
            This same project, which now holds `document`.
        """
        self._document = document
        return self

    @property
    def root(self) -> Path:
        """The folder the relative paths are read from: the one of the file, else the current one."""
        return self._document.root if self._document is not None else Path.cwd()

    @property
    def mode(self) -> str:
        """What `hmp run` does with the project: [run] mode, which a file with [calibration] writes."""
        if self.calibration is not None and "mode" not in self.run.model_fields_set:
            raise ConfigError(
                'the file holds [calibration] and does not say what to play: write mode = "calibration" '
                'in [run] to fit the parameters, or mode = "simulation" to solve the model once',
                code="E101",
            )
        return self.run.mode

    def call(self, given: Call | None = None, *, show: bool = False) -> Call:
        """What a run of this project may touch: `given`, or everything, with its data folder.

        [data] folder is read here and nowhere else. A call that names another data root than the
        project folder keeps it, so `--data-root` wins. `show` adds the display of `screen.py`.

        Parameters
        ----------
        given : Call | None, optional
            Call to start from, None for a local call on `ProjectBase.root`.
        show : bool, optional
            Add the terminal display when the call has no listener.

        Returns
        -------
        Call
            The call, whose data root is [data] `folder` when that key is set and no other data root
            was named.
        """
        call = given or Call.local(self.root)
        if show and not call.listeners:
            call = replace(call, listeners=(display(),))
        if self.data.folder is None or call.data_root != call.root:
            return call
        folder = (self.root / self.data.folder.expanduser()).resolve()
        require_path(call.bounds, folder, "[data] folder")
        return replace(call, data_root=folder)


SECTIONS = {
    "study": "Who did the study and why. A published run carries it in its metadata.",
    "run": "What is played, the name of the run, its dates and what it keeps.",
    "site": "Where the catchment is, from an outlet, a box, a polygon or a synthetic shape, and how its "
    "terrain is prepared.",
    "data": "The records and the maps the project reads. A table that is written is loaded.",
    "mesh": "How the catchment is cut into cells.",
    "model": "The aquifer: its properties, its layers, the water that enters and where it leaves.",
    "solver": "The flow solver and its numerical options. `name` picks the solver.",
    "transport": "Solutes and particles carried by the flow, one table per name.",
    "calibration": "The parameters to fit, what they are compared with, and the search.",
    "figures": "The figures drawn at the end of the run.",
    "export": "Files written at the end of the run, one `[[export]]` table each.",
    "sites": "Many catchments played with this project.",
}
"""What each section of a project file holds. The commands and the documentation read it."""


@cache
def project_class() -> type[ProjectBase]:
    """The class of a whole project.

    Returns
    -------
    type[ProjectBase]
        Pydantic class with one field per section of a project file.
    """
    flow = known_solvers()[DEFAULT_SOLVER].Options
    # each section: what it holds, and what makes it when a file leaves it out
    classes = {
        "study": (Study, Study),
        "run": (RunOptions, RunOptions),
        "site": (SiteOptions, None),
        "data": (data_class(), data_class()),
        "mesh": (MeshOptions, MeshOptions),
        "model": (ModelOptions, ModelOptions),
        "solver": (options_class("flow"), flow),
        "transport": (dict[FolderName, options_class("transport")], dict),
        "calibration": (CalibrationOptions | None, lambda: None),
        "figures": (FiguresOptions, FiguresOptions),
        "export": (list[ExportOptions], list),
        "sites": (SitesOptions | None, lambda: None),
    }
    fields = {
        name: (
            holds,
            Field(description=SECTIONS[name])
            if absent is None
            else Field(default_factory=absent, description=SECTIONS[name]),
        )
        for name, (holds, absent) in classes.items()
    }
    return create_model("Project", __base__=ProjectBase, __doc__="A whole project.", **fields)


class _ProjectSchema(GenerateJsonSchema):
    """A table that leaves out the key saying its kind may fit several classes, so any of them does."""

    def tagged_union_schema(self, schema: Any) -> dict:
        """Write a tagged union with `anyOf` in place of `oneOf`.

        A table that leaves out the key saying its kind may fit several classes.

        Parameters
        ----------
        schema : Any
            Core schema of the tagged union, from Pydantic.

        Returns
        -------
        dict
            JSON schema of the union.
        """
        written = super().tagged_union_schema(schema)
        written["anyOf"] = written.pop("oneOf")
        return written


def json_schema() -> dict:
    """The JSON schema of a project file, its short forms and its texts with a unit included.

    Returns
    -------
    dict
        JSON schema of the class of `config.schema.project_class`.
    """
    return project_class().model_json_schema(schema_generator=_ProjectSchema)
