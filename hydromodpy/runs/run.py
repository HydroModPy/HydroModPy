"""Read a run: its fields, its tables, its mesh, its project, and how far to trust it.

    run = hydromodpy.runs.open("runs/nancon")
    run.field("water_table_depth").sel(time="2002-10-15")
    run.table("budgets")
    run.grid()

`Run` holds the path and nothing else: every call reads the folder, so a run that is still being
solved reads too, up to the last step it wrote. A field that no solver stored is computed from the
ones it did (`derive.py`). A name of an older format is converted on the way (`changes.py`).

The same folder reads without HydroModPy: `xugrid.open_zarr("runs/nancon/fields.zarr")`,
`pandas.read_parquet("runs/nancon/tables/budgets.parquet")`.
"""

from __future__ import annotations

import json
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

from hydromodpy.errors import ConfigError, NotFoundError, StoreError
from hydromodpy.events import warn
from hydromodpy.fields import DIMENSIONS, FIELDS, cf_attributes, solute_slug
from hydromodpy.grid import Chain, FaceTable, Grid
from hydromodpy.runs.changes import Changes, changes
from hydromodpy.runs.folder import (
    manifest_of,
    outcome_of,
    seal_problems,
    sealed,
    status_of,
    versions,
)
from hydromodpy.runs.identity import provenance_of
from hydromodpy.store import TABLES, table_columns, table_units
from hydromodpy.terrain.dem import Raster
from hydromodpy.time import TimeAxis, select

if TYPE_CHECKING:
    import pandas as pd
    import xarray as xr

    from hydromodpy.runs.label import Label
    from hydromodpy.scoring import MetricNumbers


@dataclass(frozen=True)
class Run:
    """A run folder, read on demand.

    Parameters
    ----------
    path : Path
        Folder of the run.
    changes : Changes, optional
        Registry of the format changes, used to read an older run.
    """

    path: Path
    changes: Changes = field(default_factory=changes, repr=False, compare=False)

    # -- what it is ---------------------------------------------------------------------------

    @property
    def name(self) -> str:
        """Name of the folder."""
        return self.path.name

    @property
    def status(self) -> str:
        """`completed`, `running`, `failed`, `stopped` or `dead`."""
        return status_of(self.path)

    @property
    def run_id(self) -> str:
        """The identifier the run keeps wherever its folder goes."""
        return self.outcome()["run_id"]

    @property
    def format(self) -> int:
        """Format of the folder, refused when this version is older."""
        written = int(self.outcome().get("version", 0))
        self.changes.check(written, self.path)
        return written

    def outcome(self) -> dict:
        """`outcome.json`: status, dates, error.

        Returns
        -------
        dict
            Content of `outcome.json`.

        Raises
        ------
        NotFoundError
            When the folder holds no `outcome.json`.
        """
        found = outcome_of(self.path)
        if not found:
            raise NotFoundError(f"{self.path} holds no outcome.json, it is no run", code="E002")
        return found

    def manifest(self) -> dict:
        """`manifest.json`: the seal of a completed run.

        Returns
        -------
        dict
            Content of `manifest.json`.
        """
        return manifest_of(self.path)

    def provenance(self) -> dict:
        """`provenance.json`: version, inputs, parents.

        Returns
        -------
        dict
            Content of `provenance.json`.
        """
        return provenance_of(self.path)

    def config(self) -> dict:
        """Read the tables of the project the run played.

        `config.load(run.path / "config.toml")` gives them as options.

        Returns
        -------
        dict
            Tables of `config.toml`.
        """
        return tomllib.loads((self.path / "config.toml").read_text(encoding="utf-8"))

    def notes(self) -> dict:
        """What the user wrote about the run with `runs.note` or `hmp note`: `{key: text}`.

        Returns
        -------
        dict
            Notes by key, empty when there are none.
        """
        path = self.path / "notes.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}

    def purged(self) -> list[str]:
        """What was deleted from the run to free its disk, under the names of its manifest.

        Returns
        -------
        list[str]
            Names of the deleted entries, empty when nothing was purged.
        """
        path = self.path / "purged.json"
        return json.loads(path.read_text(encoding="utf-8"))["names"] if path.is_file() else []

    def chain(self) -> list[Run]:
        """Give the windows of the long run this one belongs to.

        They come in their order. A run that is part of none gives only itself.

        Returns
        -------
        list[Run]
            Sealed windows of the chain, or only this run.
        """
        mine = self.provenance()["chain"]
        if mine is None:
            return [self]
        parts = {}
        for path in sorted(self.path.parent.glob("*/provenance.json")):
            chain = provenance_of(path.parent)["chain"]
            if chain and chain["id"] == mine["id"] and sealed(path.parent):
                parts[chain["index"]] = Run(path.parent)
        return [parts[k] for k in sorted(parts)]

    def label(self) -> Label:
        """How far to trust the run: failed, exploratory, calibrated or evaluated, with the reason.

        Returns
        -------
        Label
            Label and its reason.
        """
        from hydromodpy.runs.label import label

        return label(self)

    def export(self, variable: str | list[str], **options: Any) -> list[Path]:
        """Write fields, series or tables in a file: `run.export("discharge", file="q.csv")`.

        Parameters
        ----------
        variable : str | list[str]
            Name or names of what to write.
        **options : Any
            Keys of `[[export]]`, such as time, period, space, every, statistic or format.

        Returns
        -------
        list[Path]
            Files written.
        """
        from hydromodpy.runs.export import ExportOptions, export

        names = [variable] if isinstance(variable, str) else list(variable)
        return export(self, ExportOptions(variable=names, **options))

    def problems(self) -> list[str]:
        """One sentence per file that changed after the seal, empty when the run is intact.

        Returns
        -------
        list[str]
            Sentences, empty when the run is intact.
        """
        return seal_problems(self.path)

    def profile(self) -> pd.DataFrame:
        """Time spent in each step of the run.

        Returns
        -------
        pd.DataFrame
            Table of `profile.parquet`.

        Raises
        ------
        NotFoundError
            When the run kept no profile.
        """
        import pandas as pd

        path = self.path / "profile.parquet"
        if not path.is_file():
            raise NotFoundError(f"{self.name} kept no profile, run it with a clock", code="E002")
        return pd.read_parquet(path)

    # -- fields -------------------------------------------------------------------------------

    def dataset(self) -> xr.Dataset:
        """Every stored array of `fields.zarr`, lazy, under the names on disk.

        Returns
        -------
        xr.Dataset
            Dataset opened from `fields.zarr`.

        Raises
        ------
        NotFoundError
            When the run has no field yet.
        """
        import xarray as xr

        store = self.path / "fields.zarr"
        if not store.is_dir():
            raise NotFoundError(f"{self.name} has no field yet ({self.status})", code="E002")
        # a run being solved has no consolidated metadata, and a sealed one costs a few ms more
        return xr.open_zarr(store, consolidated=False)

    def fields(self) -> pd.DataFrame:
        """One row per field the run gives: where it comes from, its unit, its dimensions.

        Returns
        -------
        pd.DataFrame
            Columns `field`, `source` ("stored" or "derived"), `units`, `dimensions` and
            `long_name`.
        """
        import pandas as pd

        data = self.dataset()
        rows = []
        for name, spec in FIELDS.items():
            for stored in self._stored_as(name, data):
                source = "stored"
                rows.append(
                    (stored, source, spec.units, ", ".join(data[stored].dims), spec.long_name)
                )
            if not self._stored_as(name, data) and self._gives(name, data):
                dims = ", ".join(DIMENSIONS[spec.shape])
                rows.append((name, "derived", spec.units, dims, spec.long_name))
        return pd.DataFrame(rows, columns=["field", "source", "units", "dimensions", "long_name"])

    def _stored_as(self, name: str, data: xr.Dataset) -> list[str]:
        """The arrays on disk of a field, one per solute for a field of a solute.

        Parameters
        ----------
        name : str
            Name of a field in `FIELDS`.
        data : xr.Dataset
            Dataset of the run. From `runs.run.Run.dataset`.

        Returns
        -------
        list[str]
            Names of the arrays on disk, empty when the field is not stored.
        """
        on_disk = self.changes.stored("field", name, self.format).name
        if on_disk in data:
            return [on_disk]
        return [
            v for v in data.variables if v.startswith(f"{on_disk}_") and "solute" in data[v].attrs
        ]

    def _gives(self, name: str, data: xr.Dataset) -> bool:
        """Whether a field is stored, or can be computed from what is.

        Parameters
        ----------
        name : str
            Name of a field. Set in `runs.run.Run.field` or `runs.run.Run.fields`.
        data : xr.Dataset
            Dataset of the run. From `runs.run.Run.dataset`.

        Returns
        -------
        bool
            True when the run can give it.
        """
        from hydromodpy.runs.derive import DERIVED

        if self._stored_as(name, data):
            return True
        rule = DERIVED.get(name)
        if rule is None or not all(self._gives(need, data) for need in rule.needs):
            return False
        return not rule.one_of or any(self._stored_as(term, data) for term in rule.one_of)

    def _of_a_solute(self, name: str, data: xr.Dataset) -> bool:
        """Whether a field is one per solute, stored or computed from one that is.

        Parameters
        ----------
        name : str
            Name of a field. Set in `runs.run.Run.field`.
        data : xr.Dataset
            Dataset of the run. From `runs.run.Run.dataset`.

        Returns
        -------
        bool
            True when the field carries a solute.
        """
        from hydromodpy.runs.derive import DERIVED

        stored = self._stored_as(name, data)
        if stored or name not in DERIVED:
            return any("solute" in data[v].attrs for v in stored)
        return any(self._of_a_solute(need, data) for need in DERIVED[name].needs)

    def field(self, name: str, solute: str | None = None) -> xr.DataArray:
        """A field by its name in `FIELDS`, stored or computed, with its units and its axes.

        Parameters
        ----------
        name : str
            Name of a field in `FIELDS`, or of an array of the store. An older name is converted.
        solute : str | None, optional
            Solute of a concentration, None when the run carries only one.

        Returns
        -------
        xr.DataArray
            Field with its units and axes.

        Raises
        ------
        NotFoundError
            When the field is unknown, not computed, purged, or a solute must be chosen.
        """
        from hydromodpy.runs.derive import DERIVED

        asked, name = name, self.changes.current("field", name)
        data = self.dataset()
        if name not in FIELDS and name in data:
            return data[
                name
            ]  # an array beside the fields, or the field of one solute by its full name
        if name not in FIELDS:
            raise NotFoundError(
                f"no field {asked!r}, {self.name} has {self._names(data)}", code="E002"
            )
        self._say_the_defects(name)
        if name in DERIVED and not self._stored_as(name, data):
            rule = DERIVED[name]
            if not self._gives(name, data):
                raise self._absent(name, data)
            parts = [
                self.field(need, solute if self._of_a_solute(need, data) else None)
                for need in rule.needs
            ]
            extra = [t for t in (*rule.one_of, *rule.optional) if self._stored_as(t, data)]
            if rule.one_of or rule.optional:
                parts.append({term: self.field(term) for term in extra})
            out = rule.compute(*parts).rename(name)
            out.attrs = {k: v for k, v in cf_attributes(name).items() if k != "grid_mapping"}
            if rule.needs and "solute" in parts[0].attrs:
                out.attrs["solute"] = parts[0].attrs["solute"]
            return out
        found = self._stored_as(name, data)
        if solute is not None:
            on_disk = self.changes.stored("field", name, self.format).name
            found = [v for v in found if v == f"{on_disk}_{solute_slug(solute)}"]
        if len(found) > 1:
            solutes = ", ".join(str(data[v].attrs["solute"]) for v in found)
            raise NotFoundError(f"{name} of which solute? {solutes}", code="E002")
        if not found:
            raise self._absent(name, data)
        conversion = self.changes.stored("field", name, self.format)
        array = data[found[0]]
        if conversion.factor != 1.0 or conversion.functions:
            array = array.copy(data=conversion.converted(array.values))
        if self.format != self.changes.format:
            array.attrs |= cf_attributes(name)
        return array.rename(name if found[0] == conversion.name else found[0])

    def _names(self, data: xr.Dataset) -> str:
        """List the arrays of a dataset without the mesh topology ones.

        Parameters
        ----------
        data : xr.Dataset
            Dataset of the run. From `runs.run.Run.dataset`.

        Returns
        -------
        str
            Names joined with commas.
        """
        return ", ".join(
            v for v in data.variables if v.split("_")[0] not in ("node", "edge", "face")
        )

    def _absent(self, name: str, data: xr.Dataset) -> NotFoundError:
        """Why a known field is not there, and the command that brings it back.

        Parameters
        ----------
        name : str
            Name of a known field. Set in `runs.run.Run.field`.
        data : xr.Dataset
            Dataset of the run. From `runs.run.Run.dataset`.

        Returns
        -------
        NotFoundError
            Error to raise, which names the command that brings the field back when it was purged.
        """
        from hydromodpy.runs.derive import DERIVED

        rule = DERIVED.get(name)
        needed = [name] if rule is None else [name, *rule.needs, *rule.one_of]
        if {p.partition("/")[2] for p in self.purged()} & set(needed):
            return NotFoundError(
                f"{name} was purged from {self.name}, `hmp replay {self.path}` computes it again",
                code="E002",
            )
        kept = data.attrs.get("budget_policy")
        tail = f", its budget terms were kept as {kept!r}" if name.startswith("budget_") else ""
        return NotFoundError(
            f"{self.name} did not compute {name}{tail}: it has {self._names(data)}", code="E002"
        )

    def _say_the_defects(self, variable: str) -> None:
        """Warn when the version that wrote the run is known to be wrong on this variable.

        Parameters
        ----------
        variable : str
            Name of a field or of a table. Set in `runs.run.Run.field` or `runs.run.Run.table`.
        """
        if not self.changes.defects:
            return
        version = self.provenance()["hydromodpy"]["version"]
        for defect in self.changes.defects_of(version, variable):
            warn(
                f"{self.name} was written by HydroModPy {version}, wrong on {variable}: "
                f"{defect.what}. `hmp replay {self.path}` computes it again",
                stacklevel=3,
            )

    # -- tables -------------------------------------------------------------------------------

    def raster(self, name: str) -> Raster:
        """A raster of the terrain on its own pixels: `watershed_dem` or `watershed_fill`.

        Parameters
        ----------
        name : str
            Name of a terrain raster, `watershed_dem` or `watershed_fill`.

        Returns
        -------
        Raster
            Raster on its own pixels.

        Raises
        ------
        NotFoundError
            When the run has no such raster.
        """
        import xarray as xr

        folder = self.path / "fields.zarr" / "terrain"
        if not (folder / name).is_dir():
            has = ", ".join(sorted(p.name for p in folder.glob("*") if p.is_dir())) or "none"
            raise NotFoundError(f"no raster {name!r} in {self.name}, it has {has}", code="E002")
        with xr.open_zarr(folder.parent, group=f"terrain/{name}", consolidated=False) as data:
            attrs = data["values"].attrs
            return Raster(
                np.asarray(data["values"].values),
                tuple(attrs["transform"][:6]),
                attrs["crs"],
                attrs["nodata"],
            )

    def period(self, when: Any) -> int:
        """The rank of the saved period a date, `"first"`, `"last"` or a rank names.

        Parameters
        ----------
        when : Any
            Date, "first", "last" or rank of a saved period.

        Returns
        -------
        int
            Rank of the saved period.

        Raises
        ------
        ConfigError
            When `when` names no period of the run.
        """
        data = self.dataset()
        if "time_bounds" not in data:
            raise NotFoundError(f"{self.name} has no date, nothing was solved", code="E002")
        bounds = np.asarray(data["time_bounds"].values)
        if np.issubdtype(bounds.dtype, np.datetime64):
            bounds = bounds.astype("datetime64[s]").astype(np.int64)
        n = len(bounds)
        axis = TimeAxis(
            start=np.datetime64(int(bounds[0, 0]), "s"),
            ends=bounds[:, 1].astype("datetime64[s]"),
            steady=np.zeros(n, dtype=bool),
            nstp=np.ones(n, dtype=np.int64),
            tsmult=np.ones(n),
        )
        try:
            return select(axis, when)
        except ValueError as error:
            raise ConfigError(f"{self.name}: {error}", code="E101") from None

    def downstream(self, solute: str | None = None, **options: Any) -> xr.Dataset:
        """What the released water carries down the streams, on the pixels of the DEM.

        The discharge, and with a solute its mass flow and concentration. Options: `time`, `engine`.

        Parameters
        ----------
        solute : str | None, optional
            Solute whose mass flow and concentration are added, None for the discharge only.
        **options : Any
            `time` and `engine`.

        Returns
        -------
        xr.Dataset
            Dataset on the pixels of the DEM.
        """
        from hydromodpy.runs.downstream import downstream

        return downstream(self, solute, **options)

    def tables(self) -> list[str]:
        """Names of the tables the run holds.

        Returns
        -------
        list[str]
            Sorted names.
        """
        return sorted(p.stem for p in (self.path / "tables").glob("*.parquet"))

    def table(self, name: str) -> pd.DataFrame:
        """A table by its name in `TABLES`. A table with outlines or lines is a GeoDataFrame.

        Parameters
        ----------
        name : str
            Name of a table in `TABLES`. An older name is converted.

        Returns
        -------
        pd.DataFrame
            DataFrame, or a GeoDataFrame for a table with outlines or lines.

        Raises
        ------
        NotFoundError
            When the run holds no such table.
        """
        import pyarrow.parquet as pq

        name = self.changes.current("table", name)
        on_disk = self.changes.stored("table", name, self.format).name
        path = self.path / "tables" / f"{on_disk}.parquet"
        if not path.is_file():
            raise NotFoundError(
                f"no table {name!r} in {self.name}, it has {', '.join(self.tables())}", code="E002"
            )
        self._say_the_defects(name)
        if b"geo" in (pq.read_schema(path).metadata or {}):
            import geopandas

            return geopandas.read_parquet(path)
        import pandas as pd

        frame = pd.read_parquet(path)
        if name in TABLES:
            frame.attrs["units"] = table_units(name)
        for column in table_columns(name) if name in TABLES else ():
            old = self.changes.stored("column", f"{name}.{column}", self.format)
            written = old.name.split(".", 1)[1]
            if written != column and written in frame.columns:
                frame = frame.rename(columns={written: column})
            if (old.factor != 1.0 or old.functions) and column in frame.columns:
                frame[column] = old.converted(frame[column].to_numpy())
        return frame

    def series(self, variable: str, station: str | None = None) -> pd.Series:
        """A series of the table `timeseries`, indexed by date: the discharge, a lake stage.

        Parameters
        ----------
        variable : str
            Value of the column `variable` of the table `timeseries`.
        station : str | None, optional
            Station identifier, None when only one station has this variable.

        Returns
        -------
        pd.Series
            Values indexed by date.

        Raises
        ------
        NotFoundError
            When no station or several stations match.
        """
        frame = self.table("timeseries")
        rows = frame[frame["variable"] == variable]
        if station is not None:
            rows = rows[rows["station_id"] == station]
        stations = rows["station_id"].unique()
        if len(stations) != 1:
            raise NotFoundError(
                f"{variable} at which station? {', '.join(map(str, stations)) or 'none in the run'}",
                code="E002",
            )
        return rows.set_index("time")["value"].rename(variable)

    def score(
        self,
        variable: str = "discharge",
        metric: str | Callable[[np.ndarray, np.ndarray], float] = "nse",
        station: str | None = None,
        observed: pd.Series | None = None,
        period: tuple[str, str] | None = None,
        at: tuple[float, float] | None = None,
        snap: float | None = None,
        months: Sequence[int] | None = None,
        numbers: MetricNumbers | None = None,
    ) -> float:
        """How well a series of the run matches what was measured.

        The observations are the record the run keeps, or `observed`, a series in SI with its dates.
        `metric` is a name of `scoring.METRICS`, or a function of the simulated and the observed
        values. `period` holds two days, both included, and `months` the numbers 1 to 12 of the
        only months whose days count. A discharge is the one of the catchment;
        with `at`, or `snap` metres around the gauge, it is the one of the cells that drain there.
        `numbers` holds what a metric reads beside the two series, such as the length of a season.

        Parameters
        ----------
        variable : str, optional
            Series of the run to score.
        metric : str | Callable[[np.ndarray, np.ndarray], float], optional
            Name in `scoring.METRICS`, or a function of the simulated and the observed values.
        station : str | None, optional
            Station identifier, None for no choice of station.
        observed : pd.Series | None, optional
            Observed series in SI with its dates, None for the record the run keeps.
        period : tuple[str, str] | None, optional
            Two days, both included, None for the whole record.
        at : tuple[float, float] | None, optional
            Point (x, y) whose draining cells give the discharge, None for the catchment one.
        snap : float | None, optional
            Distance in m around the gauge to place the point, None for no snapping.
        months : Sequence[int] | None, optional
            Numbers 1 to 12 of the only months whose days count, None for all.
        numbers : MetricNumbers | None, optional
            What a metric reads beside the two series, None for the defaults.

        Returns
        -------
        float
            Value of the metric.
        """
        from hydromodpy.runs.score import score_run
        from hydromodpy.scoring import MetricNumbers

        return score_run(
            self,
            variable,
            metric,
            station,
            observed,
            period,
            at,
            snap,
            months,
            numbers or MetricNumbers(),
        )

    def series_names(self) -> list[str]:
        """The variables of the table `timeseries`.

        Returns
        -------
        list[str]
            Sorted names, empty without the table.
        """
        return (
            sorted(self.table("timeseries")["variable"].unique())
            if "timeseries" in self.tables()
            else []
        )

    # -- mesh ---------------------------------------------------------------------------------

    def grid(self) -> Grid:
        """The mesh of the run, with its lines (rivers, contacts) and its zones.

        Returns
        -------
        Grid
            Mesh with its lines and zones.
        """
        data = self.dataset()
        if "node_x" not in data:
            raise NotFoundError(f"{self.name} stopped before its mesh, it has no cell", code="E002")
        xy = np.column_stack([data["node_x"].values, data["node_y"].values]).astype(float)
        cells = data["face_node_connectivity"].values.astype(np.int64)
        attrs = data.attrs
        crs = data["crs"].attrs.get("epsg_code") if "crs" in data else None
        shape = attrs.get("structured_shape")
        zones = data["face_zone"] if "face_zone" in data else None
        names = (
            tuple(zones.attrs["zone_names"]) if zones is not None else self._zones_beside_lines()
        )
        return Grid(
            vertices=xy,
            cells=cells,
            centres=np.column_stack([data["face_x"].values, data["face_y"].values]).astype(float),
            engine=str(attrs["mesh_engine"]),
            shape=None if shape is None else (int(shape[0]), int(shape[1])),
            crs=crs,
            faces=self._line_edges(names),
            chains=self._chains(),
            cell_zone=None if zones is None else zones.values.astype(np.int32),
            zone_names=names,
        )

    def _zones_beside_lines(self) -> tuple[str, ...]:
        """The zones a mesh without a zone per cell names on the two sides of its lines.

        Returns
        -------
        tuple[str, ...]
            Sorted zone names, empty without the table `line_edges`.
        """
        if "line_edges" not in self.tables():
            return ()
        rows = self.table("line_edges")
        return tuple(sorted({*rows["zone_left"].dropna(), *rows["zone_right"].dropna()}))

    def _line_edges(self, zones: tuple[str, ...]) -> FaceTable | None:
        """The mesh edges that follow a line, from the table `line_edges`.

        Parameters
        ----------
        zones : tuple[str, ...]
            Zone names, whose ranks code the two sides of a line. Set in `runs.run.Run.grid`.

        Returns
        -------
        FaceTable | None
            Table of the faces on lines, None without the table `line_edges`.
        """
        if "line_edges" not in self.tables():
            return None
        rows = self.table("line_edges").sort_values("face_row")
        families = tuple(dict.fromkeys(rows["family"]))

        def side(column: str) -> np.ndarray:
            """Code one zone column as ranks among the zones.

            Parameters
            ----------
            column : str
                Column of the table, `zone_left` or `zone_right`.

            Returns
            -------
            np.ndarray
                Rank of each row, -1 for no zone.
            """
            known = {name: i for i, name in enumerate(zones)}
            return rows[column].map(known).fillna(-1).to_numpy(np.int32)

        return FaceTable(
            names=families,
            family=rows["family"].map({f: i for i, f in enumerate(families)}).to_numpy(np.int16),
            **{c: rows[c].to_numpy(np.int64) for c in ("cell_a", "cell_b", "node_a", "node_b")},
            zone_left=side("zone_left"),
            zone_right=side("zone_right"),
        )

    def _chains(self) -> tuple[Chain, ...]:
        """The cells along each line, from upstream, from the table `line_cells`.

        Returns
        -------
        tuple[Chain, ...]
            Chains of cells, empty without the table `line_cells`.
        """
        if "line_cells" not in self.tables():
            return ()
        rows = self.table("line_cells").sort_values(["family", "chain_id", "position"])
        out = []
        for (family, chain), part in rows.groupby(["family", "chain_id"], sort=False):
            offset = part["offset_m"].to_numpy(float)
            out.append(
                Chain(
                    str(family),
                    int(chain),
                    part["cell_id"].to_numpy(np.int64),
                    None if np.isnan(offset).all() else offset,
                )
            )
        return tuple(out)


# -- finding a run ----------------------------------------------------------------------------


def open(path: Path | str) -> Run:  # noqa: A001  (runs.open reads like the built-in)
    """The run of a folder. `runs.open("runs/nancon")`.

    Parameters
    ----------
    path : Path | str
        Run folder, or its `fields.zarr`, `tables`, `manifest.json` or `outcome.json`.

    Returns
    -------
    Run
        Run of the folder.

    Raises
    ------
    NotFoundError
        When there is no run at this path.
    """
    path = Path(path).expanduser().resolve()
    if path.name in ("fields.zarr", "tables", "manifest.json", "outcome.json"):
        path = path.parent
    if not path.is_dir():
        raise NotFoundError(f"no run at {path}, check the path", code="E002")
    run = Run(path)
    run.format  # noqa: B018  (refuses a folder that is no run, or a newer format)
    return run


def named(root: Path | str, name: str) -> Run:
    """The last completed run of a name in a project, or the run of this exact folder or id.

    A solved run comes before one of the mode `prepare`, even an older one.

    Parameters
    ----------
    root : Path | str
        Folder of the project. From `Call.root` or set in `api.verbs.run_of`.
    name : str
        Name of a run, exact folder name, or identifier of at least 8 characters.

    Returns
    -------
    Run
        Run found.

    Raises
    ------
    NotFoundError
        When nothing matches.
    """
    root = Path(root)
    exact = root / "runs" / name
    known = versions(root, name)
    if exact.is_dir() and exact != (known[0] if known else None):
        return open(exact)
    done = [p for p in known if sealed(p)]
    if done:
        found = [open(p) for p in reversed(done)]
        return next((r for r in found if not r.manifest()["facts"].get("until")), found[0])
    if len(name) >= 8:
        for path in sorted((root / "runs").glob("*/outcome.json")):
            if str(outcome_of(path.parent).get("run_id", "")).startswith(name):
                return open(path.parent)
    if known:
        return open(known[-1])
    raise NotFoundError(f"no run named {name!r} in {root / 'runs'}", code="E002")


def refuse_unfinished(run: Run) -> Run:
    """The run itself, refused when it never completed.

    Parameters
    ----------
    run : Run
        Run to check.

    Returns
    -------
    Run
        Same run.

    Raises
    ------
    StoreError
        When the run never completed.
    """
    if not sealed(run.path):
        raise StoreError(f"{run.name} is {run.status}, not completed: run it again", code="E800")
    return run
