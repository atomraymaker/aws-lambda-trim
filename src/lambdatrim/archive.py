"""Deterministic zip output."""

import os
from pathlib import Path
import stat
import tempfile
import zipfile


def write_deterministic_zip(source: Path, archive: Path) -> Path:
    """Create a stable zip with sorted paths and normalized timestamps."""
    source = source.resolve()
    if archive.is_symlink():
        raise ValueError(f"Refusing to replace symlink zip output: {archive}")
    archive = archive.resolve()
    archive.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{archive.name}.", suffix=".tmp", dir=archive.parent
    )
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        with zipfile.ZipFile(
            temporary,
            mode="w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=9,
        ) as zipped:
            for path in sorted(item for item in source.rglob("*") if item.is_file()):
                relative = path.relative_to(source).as_posix()
                info = zipfile.ZipInfo(relative, date_time=(1980, 1, 1, 0, 0, 0))
                info.create_system = 3
                info.external_attr = (stat.S_IFREG | stat.S_IMODE(path.stat().st_mode)) << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                zipped.writestr(
                    info,
                    path.read_bytes(),
                    compress_type=zipfile.ZIP_DEFLATED,
                    compresslevel=9,
                )
        os.replace(temporary, archive)
    finally:
        temporary.unlink(missing_ok=True)
    return archive
