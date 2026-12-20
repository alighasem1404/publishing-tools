"""Images supplied by the user: files, folders and ZIP exports.

ZIP entries are read straight from the archive. Nothing is ever extracted, so
an entry name cannot write anywhere; unsafe archives are still refused.
"""

from __future__ import annotations

import io
import os
import re
import stat
import zipfile
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from ..config import LimitConfig
from ..models import LocalFile, MigratorError

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


class ArchiveError(MigratorError):
    pass


def from_bytes(name: str, data: bytes) -> LocalFile:
    return LocalFile(name, PurePosixPath(name.replace("\\", "/")).name, len(data), lambda: data)


def load_path(path: str | Path, limits: LimitConfig) -> list[LocalFile]:
    """Index a file, a folder (recursively) or a ZIP the user pointed at."""
    path = Path(path).expanduser()
    if path.is_dir():
        return _folder(path, limits)
    if not path.is_file():
        raise MigratorError(f"Images not found: {path}")
    if path.suffix.lower() == ".zip":
        return load_zip(path, path.name, limits)
    return [_disk_file(path, path.name, limits)]


def _disk_file(path: Path, file_id: str, limits: LimitConfig) -> LocalFile:
    def read() -> bytes:
        with open(path, "rb") as handle:
            return handle.read(limits.max_image_bytes + 1)

    return LocalFile(file_id, path.name, path.stat().st_size, read)


def _folder(root: Path, limits: LimitConfig) -> list[LocalFile]:
    found = []
    for folder, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(files):
            path = Path(folder) / name
            if path.suffix.lower() not in IMAGE_EXTS or path.is_symlink():
                continue
            found.append(_disk_file(path, path.relative_to(root).as_posix(), limits))
            if len(found) > limits.max_archive_entries:
                raise MigratorError(f"More than {limits.max_archive_entries:,} images in {root}.")
    return found


def load_zip(source: str | Path | bytes, label: str, limits: LimitConfig) -> list[LocalFile]:
    def open_source() -> BinaryIO:
        return io.BytesIO(source) if isinstance(source, bytes) else open(source, "rb")

    try:
        with open_source() as handle, zipfile.ZipFile(handle) as archive:
            entries = archive.infolist()
    except (zipfile.BadZipFile, OSError, ValueError, NotImplementedError):
        raise ArchiveError(f"{label}: this is not a readable ZIP file.") from None
    if len(entries) > limits.max_archive_entries:
        raise ArchiveError(f"{label}: too many files in the archive ({len(entries):,}).")
    if sum(e.file_size for e in entries) > limits.max_archive_bytes:
        raise ArchiveError(f"{label}: the archive is too large when unpacked.")
    found, seen = [], set()
    for entry in entries:
        _check_entry(entry, label)
        path = PurePosixPath(entry.filename)
        if entry.is_dir() or path.suffix.lower() not in IMAGE_EXTS or "__MACOSX" in path.parts:
            continue
        if entry.filename in seen:
            raise ArchiveError(f"{label}: the archive contains {entry.filename!r} twice.")
        seen.add(entry.filename)
        if entry.flag_bits & 0x1:
            raise ArchiveError(f"{label}: password-protected archives are not supported.")
        if entry.file_size > limits.max_image_bytes:
            raise ArchiveError(f"{label}: {entry.filename!r} is larger than the image size limit.")
        if entry.file_size > 1_000_000 and entry.file_size > 200 * max(entry.compress_size, 1):
            raise ArchiveError(f"{label}: {entry.filename!r} looks like a ZIP bomb.")

        def read(name: str = entry.filename) -> bytes:
            try:
                with open_source() as handle, zipfile.ZipFile(handle) as archive:
                    with archive.open(name) as member:
                        return member.read(limits.max_image_bytes + 1)
            except (zipfile.BadZipFile, OSError, KeyError, RuntimeError, EOFError,
                    NotImplementedError, ValueError) as exc:
                raise ArchiveError(f"{label}: cannot read {name!r} ({type(exc).__name__}).") from None

        found.append(LocalFile(f"{label}/{entry.filename}", path.name, entry.file_size, read))
    return found


def _check_entry(entry: zipfile.ZipInfo, label: str) -> None:
    # zipfile rewrites backslashes on Windows, so inspect the stored name.
    name = entry.orig_filename
    parts = name.replace("\\", "/").split("/")
    if (name.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", name) or ".." in parts
            or "\x00" in name):
        raise ArchiveError(f"{label}: the archive contains an unsafe path ({name!r}).")
    if stat.S_ISLNK(entry.external_attr >> 16):
        raise ArchiveError(f"{label}: the archive contains a symbolic link ({name!r}).")
