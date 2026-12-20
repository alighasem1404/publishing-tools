"""Durable local state: image cache, source mappings, assets and run journal.

Everything lives in the workspace folder on this computer and is never
committed. Source URLs are stored in full here so reruns can match them;
reports only ever contain redacted URLs.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .config import atomic_write
from .models import ImageInfo, MigratorError

SCHEMA_VERSION = 1
SCHEMA = """
CREATE TABLE IF NOT EXISTS images (
  sha256 TEXT PRIMARY KEY, format TEXT, ext TEXT, width INT, height INT, size INT, uuid TEXT);
CREATE TABLE IF NOT EXISTS sources (
  source_key TEXT PRIMARY KEY, sha256 TEXT NOT NULL, origin TEXT, local_name TEXT, updated TEXT);
CREATE TABLE IF NOT EXISTS assets (
  target TEXT, grp TEXT, sha256 TEXT, filename TEXT, path TEXT, strategy TEXT, blob TEXT,
  status TEXT, commit_sha TEXT, branch TEXT, url TEXT, error TEXT, updated TEXT,
  PRIMARY KEY (target, grp));
CREATE TABLE IF NOT EXISTS content_outputs (
  target TEXT, path TEXT, input_sha256 TEXT, output_sha256 TEXT,
  PRIMARY KEY (target, path, input_sha256, output_sha256));
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY, created TEXT, updated TEXT, status TEXT, payload TEXT);
CREATE TABLE IF NOT EXISTS journal (
  id INTEGER PRIMARY KEY, run_id TEXT, at TEXT, stage TEXT, message TEXT);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Manifest:
    def __init__(self, workspace: str | Path):
        self.workspace = Path(workspace)
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.cache = self.workspace / "cache"
        self.db_path = self.workspace / "manifest.sqlite3"
        with self._db() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, SCHEMA_VERSION):
                raise MigratorError(f"The workspace was made by another version (schema {version}).")
            db.executescript(SCHEMA)
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @contextlib.contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            with db:  # one transaction: commit on success, roll back on error
                yield db
        finally:
            db.close()

    # --- images -----------------------------------------------------------

    def store_image(self, info: ImageInfo, data: bytes) -> None:
        path = self.cache / info.sha256
        if not path.exists():
            atomic_write(path, data)
        with self._db() as db:
            db.execute("INSERT OR IGNORE INTO images VALUES (?,?,?,?,?,?,NULL)",
                       (info.sha256, info.format, info.ext, info.width, info.height, info.size))

    def image(self, sha256: str) -> ImageInfo | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM images WHERE sha256=?", (sha256,)).fetchone()
        return ImageInfo(*(row[k] for k in ("sha256", "format", "ext", "width", "height", "size"))) if row else None

    def image_bytes(self, sha256: str) -> bytes | None:
        """Cached bytes, or None when absent or damaged."""
        try:
            data = (self.cache / sha256).read_bytes()
        except FileNotFoundError:
            return None
        return data if hashlib.sha256(data).hexdigest() == sha256 else None

    def image_uuid(self, sha256: str, make) -> str:
        """The UUID for an image: generated once, then reused."""
        with self._db() as db:
            db.execute("UPDATE images SET uuid=? WHERE sha256=? AND uuid IS NULL", (make(), sha256))
            return db.execute("SELECT uuid FROM images WHERE sha256=?", (sha256,)).fetchone()[0]

    # --- source and asset mappings ----------------------------------------

    def source(self, source_key: str) -> sqlite3.Row | None:
        with self._db() as db:
            return db.execute("SELECT * FROM sources WHERE source_key=?", (source_key,)).fetchone()

    def save_source(self, source_key: str, sha256: str, origin: str, local_name: str) -> None:
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO sources VALUES (?,?,?,?,?)",
                       (source_key, sha256, origin, local_name, now()))

    def assets(self, target: str) -> dict[str, dict]:
        with self._db() as db:
            rows = db.execute("SELECT * FROM assets WHERE target=?", (target,)).fetchall()
        return {row["grp"]: dict(row) for row in rows}

    def save_asset(self, target: str, group: str, **values) -> None:
        row = self.assets(target).get(group) or {
            "target": target, "grp": group, "sha256": None, "filename": None, "path": None,
            "strategy": None, "blob": None, "status": None, "commit_sha": None, "branch": None,
            "url": None, "error": None}
        row.update(values, updated=now())
        names = ",".join(row)
        with self._db() as db:
            db.execute(f"INSERT OR REPLACE INTO assets ({names}) VALUES ({','.join('?' * len(row))})",
                       tuple(row.values()))

    # --- content files we committed ---------------------------------------

    def save_content_output(self, target: str, path: str, input_sha: str, output_sha: str) -> None:
        with self._db() as db:
            db.execute("INSERT OR IGNORE INTO content_outputs VALUES (?,?,?,?)",
                       (target, path, input_sha, output_sha))

    def is_content_output(self, target: str, path: str, input_sha: str, output_sha: str) -> bool:
        with self._db() as db:
            return db.execute(
                "SELECT 1 FROM content_outputs WHERE target=? AND path=? AND input_sha256=? "
                "AND output_sha256=?", (target, path, input_sha, output_sha)).fetchone() is not None

    def content_paths(self, target: str, input_sha: str) -> set[str]:
        with self._db() as db:
            return {r[0] for r in db.execute(
                "SELECT path FROM content_outputs WHERE target=? AND input_sha256=?",
                (target, input_sha))}

    # --- runs --------------------------------------------------------------

    def save_run(self, run_id: str, status: str, payload: dict) -> None:
        with self._db() as db:
            db.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET "
                "updated=excluded.updated, status=excluded.status, payload=excluded.payload",
                (run_id, now(), now(), status, json.dumps(payload)))

    def run(self, run_id: str) -> dict | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return {**dict(row), "payload": json.loads(row["payload"])} if row else None

    def runs(self, limit: int = 30) -> list[dict]:
        with self._db() as db:
            rows = db.execute("SELECT * FROM runs ORDER BY created DESC, rowid DESC LIMIT ?",
                              (limit,)).fetchall()
        return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]

    def log(self, run_id: str, stage: str, message: str) -> None:
        with self._db() as db:
            db.execute("INSERT INTO journal (run_id, at, stage, message) VALUES (?,?,?,?)",
                       (run_id, now(), stage, message))

    def journal(self, run_id: str) -> list[dict]:
        with self._db() as db:
            return [dict(r) for r in db.execute(
                "SELECT at, stage, message FROM journal WHERE run_id=? ORDER BY id", (run_id,))]


@contextlib.contextmanager
def exclusive_lock(path: Path, wait: float = 0) -> Iterator[None]:
    """OS file lock. It disappears by itself if the program crashes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    deadline = time.monotonic() + wait
    try:
        while True:
            try:
                handle.seek(0)
                try:
                    import msvcrt
                except ImportError:
                    import fcntl

                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise MigratorError("Another migration is already using this repository. "
                                        "Wait for it to finish, then try again.") from None
                time.sleep(0.2)
        yield
    finally:
        handle.close()  # closing releases the lock on every platform
