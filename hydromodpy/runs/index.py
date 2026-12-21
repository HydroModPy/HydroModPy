"""The index of the runs of a project: a DuckDB file, rebuilt from the run folders.

The index is disposable. `index(root)` drops it and makes one view per table of `TABLES`
over the Parquet files of every sealed run, so a query reads the runs as one table.
"""

from __future__ import annotations

from pathlib import Path

from hydromodpy.store import TABLES

INDEX = Path(".hmp") / "index.duckdb"
"""Where the index of a project sits, under its root."""


def sealed(root: Path) -> list[Path]:
    """Run folders of a project that hold a manifest, in name order."""
    return sorted(p.parent for p in (Path(root) / "runs").glob("*/manifest.json"))


def index(root: Path | str) -> Path:
    """Rebuild the index of a project and return its path."""
    import duckdb

    root = Path(root)
    path = root / INDEX
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    runs = sealed(root)
    with duckdb.connect(str(path)) as db:
        for name in TABLES:
            files = [
                str(r / "tables.parquet" / f"{name}.parquet")
                for r in runs
                if (r / "tables.parquet" / f"{name}.parquet").exists()
            ]
            if files:
                listed = ", ".join("'" + f.replace("'", "''") + "'" for f in files)
                db.execute(
                    f"CREATE TABLE {name} AS SELECT * FROM read_parquet([{listed}], union_by_name = true)"
                )
    return path


def query(root: Path | str, sql: str):
    """Rows of a SQL query on the index of a project, as a pandas frame."""
    import duckdb

    with duckdb.connect(str(Path(root) / INDEX), read_only=True) as db:
        return db.execute(sql).df()
