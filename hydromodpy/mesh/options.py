"""The [mesh] section."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class MeshOptions(BaseModel):
    """[mesh] the engine and the size of the cells."""

    model_config = ConfigDict(extra="forbid")
    engine: str = Field("regular", description="Mesh engine, a key of ENGINES.")
    cell_size: float | None = Field(
        None, gt=0, description="Cell size in m, the DEM pixel by default."
    )
    export: list[str] = Field(default_factory=list, description="Mesh exports (later lot).")
