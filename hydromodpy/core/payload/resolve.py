"""Resolve the data a project's TOML files reference, the way a run resolves them.

One resolver for the example catalog (``python -m tools.dev examples manifest``) and for
``hmp publish --package``: it reads every authored configuration through the
loader of a run, so a step file that only overrides ``station_ids``
inherits the source of its parent, and returns the files of ``data/`` each
one names, the station rows their registries hold, and the files of the
project it names. A reference it cannot resolve to exactly one file is an
error, never a pick.

``authored_configs``, ``authored_files`` and ``project_data`` find the data that the
TOML files of a project reference, the way a run resolves them.
"""

from __future__ import annotations

import csv
import os
import re
import tomllib
from pathlib import Path

from hydromodpy.core.config_kit.root import RootConfig
from hydromodpy.core.exceptions import ConfigError
from hydromodpy.core.payload.index import PayloadStation
from hydromodpy.core.state.layout import PROJECT_MARKER_FILENAME
from hydromodpy.core.toml_io.loader import load_toml_with_base_config
from hydromodpy.core.toml_io.paths import is_workspace_name, workspace_file

AUTHORED_SUFFIXES: tuple[str, ...] = (".toml", ".md", ".py")
"""What counts as a file the author of a project wrote, at the project root."""

_STATION_FILE_RE = re.compile(
    r"^(?P<prefix>.+)_(?:file|custom)_(?P<station>.+)_(?P<start>\d{8})_(?P<end>\d{8})"
    r"_(?P<freq>[A-Za-z]+)\.(?P<suffix>csv|parquet)$"
)
"""The ``data/<variable>/`` naming contract, which is how a station id resolves."""


def authored_files(project_dir: Path) -> list[Path]:
    """Return the files at the project root that its author wrote.

    These are the TOML, Markdown and Python files, and the site and recipe tables
    the ``[sites]`` section of ``project.toml`` names. A leading underscore or dot
    marks a scratch or machine-local file, which is how a working checkout keeps
    its own clutter out of what ships.
    """
    written = {
        path
        for path in project_dir.iterdir()
        if path.is_file()
        and path.suffix in AUTHORED_SUFFIXES
        and not path.name.startswith(("_", "."))
    }
    return sorted(written | _site_tables(project_dir))


def _site_tables(project_dir: Path) -> set[Path]:
    """Return the tables ``[sites] table`` and ``recipes_table`` of project.toml name.

    A table outside the project root is refused, since a project travels by the
    files at its root.
    """
    marker = project_dir / PROJECT_MARKER_FILENAME
    if not marker.is_file():
        return set()
    sites = tomllib.loads(marker.read_text(encoding="utf-8")).get("sites")
    if not isinstance(sites, dict):
        return set()
    tables = set()
    for key in ("table", "recipes_table"):
        name = sites.get(key)
        if not isinstance(name, str):
            continue
        table = Path(os.path.normpath(project_dir / name))
        if table.parent != Path(os.path.normpath(project_dir)) or not table.is_file():
            raise ConfigError(
                f"{marker}: [sites] {key} = {name!r} is no file at the root of the project, "
                "and a project travels by the files at its root. Move the table there."
            )
        tables.add(project_dir / table.name)
    return tables


def authored_configs(project_dir: Path) -> list[Path]:
    """Return the TOML configurations among the authored files of a project."""
    return [path for path in authored_files(project_dir) if path.suffix == ".toml"]


def project_data(
    project_dir: Path, data_root: Path, *, root: RootConfig | None
) -> tuple[list[Path], tuple[PayloadStation, ...]]:
    """Resolve every data file and station row the project's authored TOMLs reference.

    Each config is read through the run pipeline's own loader, so a variant
    that only overrides ``station_ids`` inherits the ``source`` and ``path``
    its parent declared, exactly as it does at run time. The union over all of
    them and not just over one entry point: every step file and run variant
    travels with the project, so each one has to find its inputs. A path that
    names a file of the project is returned as it is. The caller passes the
    ``RootConfig`` it holds, or ``None`` to read a file the way it is written.
    """
    found: set[Path] = set()
    stations: dict[tuple[str, str], PayloadStation] = {}
    for config in authored_configs(project_dir):
        document = load_toml_with_base_config(config, root=root)
        found.update(_references(document, data_root, config))
        for station in _station_rows(document, data_root, config):
            stations[(station.dest, station.id)] = station
    return sorted(found), tuple(stations[key] for key in sorted(stations))


def _references(document: dict, data_root: Path, config: Path) -> set[Path]:
    resolved: set[Path] = set()

    data_section = document.get("data")
    if isinstance(data_section, dict):
        for variable, section in data_section.items():
            if not isinstance(section, dict):
                continue
            for source in section.get("sources", ()):
                resolved.update(_source_files(variable, source, document, data_root, config))

    # A solver section may name a mesh bundle it reads as its cell mesh.
    for solver_options in document.get("solver", {}).values():
        if not (isinstance(solver_options, dict) and solver_options.get("exchange_mesh")):
            continue
        mesh_ref = str(solver_options["exchange_mesh"])
        local = (config.parent / mesh_ref).resolve()
        if local.exists():
            resolved.add(local)
        else:
            resolved.add(_locate_by_name(mesh_ref, data_root, config))

    # Loose paths outside [data]: the mapped networks of a calibration output.
    for path in _loose_paths(document):
        resolved.add(_locate_by_name(path, data_root, config))

    # Any other key that names a data file: a catchment polygon, a forcing file.
    others = {key: value for key, value in document.items() if key != "data"}
    resolved.update(_named_files(others, data_root, config))
    return resolved | _shapefile_parts(resolved)


_SHAPEFILE_PARTS = (".shx", ".dbf", ".prj", ".cpg")
"""The files a ``.shp`` is read with, shipped beside it when they exist."""


def _named_files(node: object, data_root: Path, config: Path) -> set[Path]:
    """Return the data files a text value names, anywhere under ``node``.

    A workspace name is looked up by its file name under ``data_root``. Any
    other text is kept when, read from the folder of the configuration, it
    lands on a file of ``data_root``. Text that is not a path lands on nothing.
    """
    if isinstance(node, dict):
        node = list(node.values())
    if isinstance(node, list):
        return {path for item in node for path in _named_files(item, data_root, config)}
    if not isinstance(node, str) or not node:
        return set()
    if is_workspace_name(node):
        name = node.split(":", 1)[1]
        return set() if name in ("", ".") else {_locate_by_name(name, data_root, config)}
    candidate = Path(os.path.normpath(config.parent / node))
    # os.path.isfile, since Path.is_file may raise on a long caption that is no path.
    if os.path.isfile(candidate) and candidate.is_relative_to(os.path.normpath(data_root)):
        return {candidate}
    return set()


def _shapefile_parts(paths: set[Path]) -> set[Path]:
    """Return the files that travel with each shapefile of ``paths``."""
    return {
        part
        for path in paths
        if path.suffix.lower() == ".shp"
        for part in (path.with_suffix(suffix) for suffix in _SHAPEFILE_PARTS)
        if part.is_file()
    }


_OLD_MAP_KEYS = {"stream_geometry_path", "minimal_stream_geometry_path"}


def _loose_paths(document: dict) -> list[str]:
    names: list[str] = []
    outputs = document.get("calibration", {}).get("outputs", {})
    if isinstance(outputs, dict):
        for output in outputs.values():
            if isinstance(output, dict) and _OLD_MAP_KEYS & output.keys():
                raise ConfigError(
                    f"a network output names its map with {', '.join(sorted(_OLD_MAP_KEYS & output.keys()))}, "
                    "which only a pre-release of 2.0 wrote, so no file would ship. Write it as "
                    "map.complete or map.permanent."
                )
            maps = output.get("map") if isinstance(output, dict) else None
            for role in ("complete", "permanent"):
                named = maps.get(role) if isinstance(maps, dict) else None
                if named and named != "data.hydrography":
                    names.append(str(named))
    return names


def _stations_of(source: dict, document: dict) -> list[str]:
    """Return the stations a folder source reads: its ``station_ids``, else the gauge.

    A station source that names no station reads ``[site] gauge`` at run time
    (``hydromodpy.data.sites.gauge``), so the manifest ships the files of the gauge.
    """
    stations = [str(item) for item in source.get("station_ids", ())]
    if stations:
        return stations
    site = document.get("site")
    gauge = site.get("gauge") if isinstance(site, dict) else None
    return [str(gauge)] if gauge else []


def _source_files(
    variable: str, source: dict, document: dict, data_root: Path, config: Path
) -> list[Path]:
    """Resolve one ``[[data.<variable>.sources]]`` entry to files on disk.

    A folder is a station folder, whose files are picked by station id, the
    way a run picks them at load time.
    """
    if not isinstance(source, dict) or source.get("source") != "file":
        return []
    raw = source.get("path")
    if not raw:
        return []
    target = _declared_path(str(raw), variable, data_root, config)
    if target.is_file():
        return [target]
    if not target.is_dir():
        raise ConfigError(f"{config.name} names {raw!r}, which is not at {target}.")
    stations = _stations_of(source, document)
    if not stations:
        raise ConfigError(
            f"{config.name} points {variable} at the folder {raw!r} with neither "
            f"station_ids nor [site] gauge, so the manifest cannot tell which files the "
            f"example needs."
        )
    return [_station_file(target, station, config) for station in stations]


def _declared_path(raw: str, variable: str, data_root: Path, config: Path) -> Path:
    """Return the file or folder a source path names, as a run reads it.

    A workspace name is read under ``data/<variable>/``, any other path from
    the folder of the configuration. Both are normalised lexically, so
    ``../../data/x.tif`` and ``workspace:x.tif`` name one file once in the
    union over the configs.
    """
    if is_workspace_name(raw):
        return workspace_file(raw, role=variable, data_dir=data_root)
    return Path(os.path.normpath(config.parent / raw))


def _station_rows(document: dict, data_root: Path, config: Path) -> list[PayloadStation]:
    """Return the registry row of every station a station source names.

    A station file carries values only: its coordinates, CRS and unit live in
    ``<variable>_file_LOC.csv`` of its folder, and a load without that row fails.
    A source that names one chronicle CSV is read with the registry of the
    chronicle's folder, so its station row ships too. A named CSV in a folder
    without a registry is no station chronicle and brings no row.
    """
    rows: list[PayloadStation] = []
    data_section = document.get("data")
    if not isinstance(data_section, dict):
        return rows
    for variable, section in data_section.items():
        if not isinstance(section, dict):
            continue
        for source in section.get("sources", ()):
            if not isinstance(source, dict) or source.get("source") != "file":
                continue
            if not source.get("path"):
                continue
            target = _declared_path(str(source["path"]), variable, data_root, config)
            named = target.is_file() and target.suffix.lower() == ".csv"
            if not named and not target.is_dir():
                continue
            folder = target.parent if named else target
            registry = folder / f"{variable}_file_LOC.csv"
            if not registry.is_file():
                registry = folder / f"{variable}_custom_LOC.csv"
            if not registry.is_file():
                if named:
                    continue
                raise ConfigError(
                    f"{config.name} reads {variable} stations, and {registry} does not exist."
                )
            with registry.open(newline="", encoding="utf-8") as handle:
                known = {row["id"]: row for row in csv.DictReader(handle)}
            stations = _stations_of(source, document)
            if named and not stations and len(known) == 1:
                stations = list(known)
            if named and len(stations) != 1:
                raise ConfigError(
                    f"{config.name} names the chronicle {target.name}, which belongs to one "
                    f"station, and the source names {len(stations)}. Set station_ids, or "
                    "[site] gauge, to the station of the file."
                )
            for station in stations:
                row = known.get(str(station))
                if row is None:
                    raise ConfigError(
                        f"{config.name} asks for station {station!r}, which has no row in "
                        f"{registry}."
                    )
                rows.append(
                    PayloadStation(
                        dest=f"data/{variable}/{registry.name}",
                        row=tuple((key, value) for key, value in row.items() if key is not None),
                    )
                )
    return rows


def _station_file(folder: Path, station: str, config: Path) -> Path:
    matches = [
        path
        for path in sorted(folder.glob("*"))
        if (match := _STATION_FILE_RE.match(path.name)) and match.group("station") == station
    ]
    if len(matches) != 1:
        raise ConfigError(
            f"{config.name} asks for station {station!r} in {folder}: "
            f"{len(matches)} file(s) match the data naming contract, expected exactly 1."
        )
    return matches[0]


def _locate_by_name(name: str, data_root: Path, config: Path) -> Path:
    target = Path(name).name
    matches = sorted(path for path in data_root.glob(f"*/{target}") if path.is_file())
    if len(matches) != 1:
        raise ConfigError(
            f"{config.name} names {name!r}: {len(matches)} file(s) carry that name under "
            f"{data_root}, expected exactly 1."
        )
    return matches[0]


__all__ = ["AUTHORED_SUFFIXES", "authored_configs", "authored_files", "project_data"]
