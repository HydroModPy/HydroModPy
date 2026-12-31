"""The 7z archives of the IGN, unpacked without their folders.

The IGN nests its files under up to 131 characters of folder names, more than Windows
leaves below an ordinary project (`platform.WINDOWS_PATH_LIMIT`).
"""

from __future__ import annotations

import io
import os
from pathlib import Path


def unpack_flat(archive: Path, into: Path, suffix: str) -> list[Path]:
    """Write the members of a 7z whose path ends with `suffix` straight into one folder.

    Parameters
    ----------
    archive : Path
        `.7z` archive to read.
    into : Path
        Existing folder that receives the files, under their bare names.
    suffix : str
        End of the paths kept, such as `.asc` or `/OCCUPATION_SOL.gpkg`.

    Returns
    -------
    list[Path]
        Files written, sorted. Empty when no member matches.

    Raises
    ------
    FileExistsError
        When two members have the same name, or a file is already there.
    """
    import py7zr
    from py7zr.io import Py7zIO, WriterFactory

    class FlatFile(io.FileIO, Py7zIO):
        def size(self) -> int:
            return os.fstat(self.fileno()).st_size

    written: dict[Path, FlatFile] = {}

    class FlatFolder(WriterFactory):
        def create(self, filename: str) -> FlatFile:
            path = into / Path(filename).name
            written[path] = FlatFile(path, "x+")
            return written[path]

    with py7zr.SevenZipFile(archive) as packed:
        members = [name for name in packed.getnames() if name.endswith(suffix)]
        try:
            packed.extract(targets=members, factory=FlatFolder())
        finally:
            for file in written.values():
                file.close()  # py7zr 1.0 leaves them open, and Windows removes no open file
    return sorted(written)
