"""What the panels of the catchment card read of a prepare run.

The ``overview`` step of a prepare run fills it from the context of the run, and
``display.overview`` draws from it. It lives in ``core`` so ``display`` does not
read ``workflow``. Sibling layer types (``CatchmentDelineation``, ``GeographicDerivedFeatures``,
``DomainGeographicContext``) are kept as ``Any`` so ``core`` stays a leaf
of the import DAG.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hydromodpy.core.state.run_state import LoadedDataContext

if TYPE_CHECKING:
    from hydromodpy.core.workspace.workspace import WorkspaceLayout


@dataclass
class DataOverviewState:
    """The catchment, the derived features and the loaded data the card is drawn from.

    ``cfg`` is the root :class:`HydroModPyConfig` instance. It is typed
    ``Any`` so this module stays in the ``core`` leaf layer (the architecture
    contract forbids ``core -> config`` even under TYPE_CHECKING).
    """

    cfg: Any
    config_path: Path | None = None
    workspace: WorkspaceLayout | None = None
    geographic: Any = None
    geographic_features: Any = None
    domain_geographic: Any = None
    loaded_data: LoadedDataContext = field(default_factory=LoadedDataContext)
