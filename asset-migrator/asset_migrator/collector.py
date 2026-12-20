"""Pairs images the user saves from their own browser with the links of the book.

One link is open at a time. The collector watches the download folder and takes
the file that was saved for it. Windows records where a browser saved a file
from, so that address is trusted first; otherwise the filename has to fit the
open link. Unrelated downloads are left alone, and nothing is moved or deleted.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

from .config import LimitConfig, atomic_write
from .models import LocalFile, MigratorError
from .namelist import image_id
from .naming import parse_midjourney
from .providers.local_files import IMAGE_EXTS, from_bytes
from .scanner import source_key
from .validator import validate_image


def downloads_folder() -> Path:
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion"
                                                          r"\Explorer\User Shell Folders") as key:
                value = winreg.QueryValueEx(key, "{374DE290-123F-4565-9164-39C4925E467B}")[0]
            return Path(os.path.expandvars(value))
        except OSError:
            pass
    return Path.home() / "Downloads"


def saved_from(path: Path) -> str:
    """Address a Windows browser noted for a downloaded file, or ''."""
    if sys.platform != "win32":
        return ""
    try:
        with open(f"{path}:Zone.Identifier", encoding="utf-8", errors="replace") as handle:
            found = re.search(r"^HostUrl=(.+)$", handle.read(20_000), re.M)
    except OSError:
        return ""
    return found[1].strip() if found else ""


class Store:
    """Saved images by link, kept so that closing the app loses nothing."""

    def __init__(self, workspace: str | Path):
        self.root = Path(workspace) / "saved-images"

    def _stem(self, key: str) -> str:
        return hashlib.sha256(key.encode()).hexdigest()[:32]

    def add(self, key: str, data: bytes, ext: str) -> None:
        self.remove(key)
        self.root.mkdir(parents=True, exist_ok=True)
        atomic_write(self.root / f"{self._stem(key)}.{ext}", data)

    def get(self, key: str) -> LocalFile | None:
        for path in self.root.glob(f"{self._stem(key)}.*"):
            return LocalFile(f"saved/{path.name}", path.name, path.stat().st_size, path.read_bytes)
        return None

    def remove(self, key: str) -> None:
        for path in self.root.glob(f"{self._stem(key)}.*"):
            path.unlink()


class Collector:
    def __init__(self, links: list[str], folder: Path, store: Store, limits: LimitConfig, hosts: list[str]):
        if not folder.is_dir():
            raise MigratorError(f"This folder does not exist: {folder}")
        self.links, self.folder, self.store = list(links), folder, store
        self.limits, self.hosts = limits, hosts
        self.waiting, self.total, self.saved = list(links), len(links), 0
        self.seen = self._files()
        self.sizes: dict[Path, tuple] = {}

    @property
    def current(self) -> str | None:
        return self.waiting[0] if self.waiting else None

    def skip(self) -> None:
        self.waiting = self.waiting[1:]

    def _files(self) -> dict[Path, tuple]:
        found = {}
        try:
            for entry in os.scandir(self.folder):
                if Path(entry.name).suffix.lower() in IMAGE_EXTS and entry.is_file(follow_symlinks=False):
                    info = os.stat(entry.path)
                    found[Path(entry.path)] = (info.st_size, info.st_mtime_ns)
        except OSError:
            pass  # the folder can be briefly unavailable; the next look tries again
        return found

    def poll(self) -> int:
        """Take newly finished files. Returns how many links got their image."""
        taken = 0
        now = self._files()
        for path, mark in sorted(now.items(), key=lambda p: p[1][1]):
            if self.seen.get(path) == mark:
                continue
            if self.sizes.get(path) != mark:  # still being written
                self.sizes[path] = mark
                continue
            key = self._link_for(path)
            if key is None:
                self.seen[path] = mark
                continue
            try:
                data = path.read_bytes()
                info = validate_image(data, self.limits, None)
            except (MigratorError, OSError):
                continue  # unfinished or not an image; looked at again
            self.store.add(key, data, info.ext)
            self.seen[path] = mark
            self.waiting.remove(key)
            self.saved += 1
            taken += 1
        return taken

    def _link_for(self, path: Path) -> str | None:
        origin = source_key(saved_from(path), self.hosts)
        if origin:
            if origin in self.waiting:
                return origin
            same = [k for k in self.waiting if image_id(k) and image_id(k) == image_id(origin)]
            return same[0] if len(same) == 1 else None
        if not self.current:
            return None
        url_path = unquote(urlsplit(self.current).path)
        wanted, named = parse_midjourney(url_path), parse_midjourney(path.name)
        if named:
            number = named.variant or (f"0_{named.loose_index}" if named.loose_index else "")
            fits = wanted and wanted.job_id == named.job_id and wanted.variant == number
            return self.current if fits else None
        stem = re.escape(PurePosixPath(url_path).stem)
        return self.current if re.fullmatch(rf"{stem}(?: ?\(\d+\))?", path.stem, re.I) else None
