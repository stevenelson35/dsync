"""Persistent per-drive file inventories."""

import hashlib
import json
import os
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

INVENTORY_VERSION = 1
META_DIR = ".dsync"
DB_NAME = "inventory.sqlite3"
MARKER_NAME = "drive.json"


class InventoryError(Exception):
    pass


@dataclass
class ScanStats:
    scanned: int = 0
    hashed: int = 0
    reused: int = 0
    added: int = 0
    changed: int = 0
    removed: int = 0


def _sha256(path: Path, progress: Callable[[], None] | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
            if progress:
                progress()
    return digest.hexdigest()


def meta_dir(root: Path) -> Path:
    return root / META_DIR


def database(root: Path) -> Path:
    return meta_dir(root) / DB_NAME


def initialize(root: Path, name: str) -> dict:
    root = root.resolve()
    if not root.is_dir():
        raise InventoryError(f"Drive root does not exist: {root}")
    directory = meta_dir(root)
    directory.mkdir(exist_ok=True)
    marker = directory / MARKER_NAME
    if marker.exists():
        data = json.loads(marker.read_text())
        if data["name"] != name:
            raise InventoryError(
                f"Drive is already registered as {data['name']!r}; reinitializing it as {name!r} is unsafe."
            )
        return data
    data = {
        "version": INVENTORY_VERSION,
        "id": uuid.uuid4().hex,
        "name": name,
        "initialized_at": datetime.now(timezone.utc).isoformat(),
    }
    partial = marker.with_suffix(".json.partial")
    partial.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(partial, marker)
    connect(root).close()
    return data


def marker(root: Path) -> dict:
    path = meta_dir(root) / MARKER_NAME
    if not path.is_file():
        raise InventoryError(f"{root} is not a registered dsync drive. Run `dsync init` first.")
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise InventoryError(f"Cannot read drive marker {path}: {exc}") from exc
    if (not isinstance(data, dict) or not isinstance(data.get("id"), str) or not data["id"]
            or not isinstance(data.get("name"), str) or not data["name"]):
        raise InventoryError(f"Invalid drive marker: {path}")
    return data


SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    verified_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    full INTEGER NOT NULL,
    scanned INTEGER,
    hashed INTEGER,
    reused INTEGER,
    added INTEGER,
    changed INTEGER,
    removed INTEGER
);
"""


def connect(root: Path) -> sqlite3.Connection:
    path = database(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


def iter_files(root: Path):
    metadata = meta_dir(root).resolve()
    for current, dirs, files in os.walk(root):
        current_path = Path(current)
        dirs[:] = [name for name in dirs if (current_path / name).resolve() != metadata]
        for name in files:
            path = current_path / name
            try:
                stat = path.stat(follow_symlinks=False)
            except OSError:
                continue
            if path.is_symlink() or not path.is_file():
                continue
            yield path.relative_to(root).as_posix(), path, stat


def scan(root: Path, full: bool = False,
         progress: Callable[[ScanStats], None] | None = None) -> ScanStats:
    root = root.resolve()
    marker(root)
    stats = ScanStats()
    conn = connect(root)
    started = datetime.now(timezone.utc).isoformat()
    cursor = conn.execute(
        "INSERT INTO scans (started_at, full) VALUES (?, ?)", (started, int(full))
    )
    previous = {r["path"]: r for r in conn.execute("SELECT * FROM files")}
    seen: set[str] = set()
    now = datetime.now(timezone.utc).isoformat()
    try:
        for relative, path, stat in iter_files(root):
            seen.add(relative)
            old = previous.get(relative)
            unchanged = old and old["size"] == stat.st_size and old["mtime_ns"] == stat.st_mtime_ns
            if unchanged and not full:
                digest = old["sha256"]
                stats.reused += 1
                conn.execute(
                    "UPDATE files SET verified_at = ? WHERE path = ?", (now, relative)
                )
            else:
                digest = _sha256(path, (lambda: progress(stats)) if progress else None)
                stats.hashed += 1
                if old is None:
                    stats.added += 1
                elif old["sha256"] != digest or not unchanged:
                    stats.changed += 1
                conn.execute(
                    """INSERT INTO files (path, size, mtime_ns, sha256, verified_at)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(path) DO UPDATE SET size = excluded.size,
                         mtime_ns = excluded.mtime_ns, sha256 = excluded.sha256,
                         verified_at = excluded.verified_at""",
                    (relative, stat.st_size, stat.st_mtime_ns, digest, now),
                )
            stats.scanned += 1
            if progress:
                progress(stats)
        missing = sorted(set(previous) - seen)
        stats.removed = len(missing)
        conn.executemany("DELETE FROM files WHERE path = ?", [(path,) for path in missing])
        conn.execute(
            """UPDATE scans SET finished_at = ?, scanned = ?, hashed = ?, reused = ?,
               added = ?, changed = ?, removed = ? WHERE id = ?""",
            (now, stats.scanned, stats.hashed, stats.reused, stats.added, stats.changed,
             stats.removed, cursor.lastrowid),
        )
        conn.commit()
        return stats
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def files(root: Path) -> dict[str, sqlite3.Row]:
    marker(root)
    conn = connect(root)
    try:
        return {r["path"]: r for r in conn.execute("SELECT * FROM files")}
    finally:
        conn.close()


def summary(root: Path) -> dict:
    info = marker(root)
    conn = connect(root)
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS count, COALESCE(SUM(size), 0) AS bytes FROM files"
        ).fetchone()
        last = conn.execute(
            "SELECT * FROM scans WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return {
            **info,
            "files": row["count"],
            "bytes": row["bytes"],
            "last_scan": dict(last) if last else None,
        }
    finally:
        conn.close()
