"""The one SHA-256 digest of a file on disk."""

from __future__ import annotations

import hashlib
from pathlib import Path


def sha256_of(path: str | Path) -> str:
    """Return the hex SHA-256 of a file, read in chunks."""
    return sha256_and_size(path)[0]


def sha256_and_size(path: str | Path) -> tuple[str, int]:
    """Return the hex SHA-256 and the size in bytes of a file, read in chunks by hashlib."""
    with Path(path).open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256")
        return digest.hexdigest(), handle.tell()


__all__ = ["sha256_and_size", "sha256_of"]
