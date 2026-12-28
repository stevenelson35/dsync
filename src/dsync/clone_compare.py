"""Read-only, indexed comparison of all members of a clone set."""

import hashlib
import os
import sqlite3
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from .clones import CloneError, CloneRegistry
from .inventory import InventoryError, marker


_DIFFERENCES_SQL = """SELECT path, SUM(copies) AS present, COUNT(*) AS versions
                      FROM (SELECT path, kind, size, digest, COUNT(*) AS copies
                            FROM clone_entries WHERE set_id=?
                            GROUP BY path, kind, size, digest)
                      GROUP BY path HAVING present != ? OR versions != 1
                      ORDER BY path"""


@dataclass
class Comparison:
    registry: CloneRegistry
    set_id: str
    members: int

    def differences(self) -> sqlite3.Cursor:
        return self.registry.conn.execute(_DIFFERENCES_SQL, (self.set_id, self.members))

    def differences_page(self, limit: int, offset: int) -> sqlite3.Cursor:
        return self.registry.conn.execute(
            _DIFFERENCES_SQL + " LIMIT ? OFFSET ?", (self.set_id, self.members, limit, offset)
        )

    def details(self, path: str) -> sqlite3.Cursor:
        return self.registry.conn.execute(
            """SELECT m.drive_name, m.drive_id, m.relative_path,
                      e.kind, e.size, e.digest
               FROM members m LEFT JOIN clone_entries e
                 ON e.set_id=m.set_id AND e.drive_id=m.drive_id
                 AND e.member_path=m.relative_path AND e.path=?
               WHERE m.set_id=? ORDER BY m.drive_name, m.relative_path""",
            (path, self.set_id),
        )


def _entries(root: Path) -> Iterator[tuple[str, Path, os.stat_result]]:
    def raise_error(error: OSError) -> None:
        raise error

    for current, dirs, files in os.walk(root, onerror=raise_error, followlinks=False):
        base = Path(current)
        if base == root and ".dsync" in dirs:
            dirs.remove(".dsync")
        for name in dirs + files:
            path = base / name
            info = path.stat(follow_symlinks=False)
            if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise CloneError(f"Unsupported non-regular file or symlink: {path}")
            yield path.relative_to(root).as_posix(), path, info


def _fingerprint(info: os.stat_result) -> tuple[int, int, int, str, str]:
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns, str(info.st_dev), str(info.st_ino)


def _hash_file(path: Path, expected: os.stat_result, progress: Callable[[], None] | None) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or _fingerprint(before) != _fingerprint(expected):
            raise CloneError(f"File changed while scanning: {path}")
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
            if progress:
                progress()
        if _fingerprint(os.fstat(stream.fileno())) != _fingerprint(before):
            raise CloneError(f"File changed while hashing: {path}")
    if _fingerprint(path.stat(follow_symlinks=False)) != _fingerprint(before):
        raise CloneError(f"File changed while hashing: {path}")
    return digest.hexdigest()


def _member_path(member: sqlite3.Row) -> Path:
    if not member["root"]:
        raise CloneError(f"Drive {member['drive_name']!r} is not mapped; comparison is incomplete.")
    root = Path(member["root"])
    try:
        root = root.resolve(strict=True)
        if marker(root)["id"] != member["drive_id"]:
            raise CloneError(f"Drive marker changed at {root}; comparison is incomplete.")
        directory = (root / member["relative_path"]).resolve(strict=True)
        directory.relative_to(root)
        if not directory.is_dir():
            raise CloneError(f"Clone directory is not a directory: {directory}")
        if directory != root and directory.relative_to(root).parts[0] == ".dsync":
            raise CloneError(f"Clone directory is inside dsync metadata: {directory}")
        return directory
    except (OSError, ValueError, InventoryError) as exc:
        raise CloneError(f"Cannot access clone member {member['drive_name']!r} at {root}: {exc}") from exc


def compare_set(
    registry: CloneRegistry,
    name: str,
    *,
    full: bool = False,
    progress: Callable[[str, int, int, int], None] | None = None,
) -> Comparison:
    set_id = registry.get_set(name)["id"]
    members = registry.members(name)
    if len(members) < 2:
        raise CloneError("Comparison requires at least two clone members.")
    paths = [_member_path(member) for member in members]
    try:
        root_stats = [path.stat() for path in paths]
    except OSError as exc:
        raise CloneError(f"Cannot access clone member during setup: {exc}") from exc
    root_ids = [(info.st_dev, info.st_ino) for info in root_stats]
    for index, path in enumerate(paths):
        for other in paths[:index]:
            if path == other or path in other.parents or other in path.parents:
                raise CloneError(f"Clone member directories overlap: {path} and {other}")
    conn = registry.conn
    conn.execute(
        """CREATE TABLE IF NOT EXISTS clone_entries (
            set_id TEXT NOT NULL, drive_id TEXT NOT NULL, member_path TEXT NOT NULL,
            path TEXT NOT NULL, kind TEXT NOT NULL, size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, device TEXT NOT NULL,
            inode TEXT NOT NULL, digest TEXT NOT NULL, scan_id TEXT NOT NULL,
            PRIMARY KEY (set_id, drive_id, member_path, path),
            FOREIGN KEY (set_id, drive_id, member_path)
                REFERENCES members (set_id, drive_id, relative_path)
        )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS clone_entries_by_path ON clone_entries (set_id, path)")
    try:
        with conn:
            for member, root in zip(members, paths):
                scan_id = uuid.uuid4().hex
                key = (set_id, member["drive_id"], member["relative_path"])
                checked = hashed = reused = 0
                label = f"{member['drive_name']} [{member['drive_id'][:8]}]:{member['relative_path']}"
                for relative, path, info in _entries(root):
                    if stat.S_ISDIR(info.st_mode):
                        kind, size, digest = "dir", 0, ""
                    else:
                        kind, size = "file", info.st_size
                        previous = conn.execute(
                            """SELECT size, mtime_ns, ctime_ns, device, inode, digest
                               FROM clone_entries WHERE set_id=? AND drive_id=? AND member_path=? AND path=?
                               AND kind='file'""",
                            (*key, relative),
                        ).fetchone()
                        if not full and previous and tuple(previous[:5]) == _fingerprint(info):
                            digest = previous["digest"]
                            reused += 1
                        else:
                            digest = _hash_file(
                                path, info, (lambda: progress(label, checked, hashed, reused)) if progress else None
                            )
                            hashed += 1
                        checked += 1
                        if progress:
                            progress(label, checked, hashed, reused)
                    conn.execute(
                        """INSERT INTO clone_entries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(set_id, drive_id, member_path, path) DO UPDATE SET
                           kind=excluded.kind, size=excluded.size, mtime_ns=excluded.mtime_ns,
                           ctime_ns=excluded.ctime_ns, device=excluded.device, inode=excluded.inode,
                           digest=excluded.digest, scan_id=excluded.scan_id""",
                        (*key, relative, kind, size, info.st_mtime_ns, info.st_ctime_ns,
                         str(info.st_dev), str(info.st_ino), digest, scan_id),
                    )
                conn.execute(
                    "DELETE FROM clone_entries WHERE set_id=? AND drive_id=? AND member_path=? AND scan_id!=?",
                    (*key, scan_id),
                )
                if progress:
                    progress(label, checked, hashed, reused)
            for member, original, identity in zip(members, paths, root_ids):
                current = _member_path(member)
                info = current.stat()
                if current != original or (info.st_dev, info.st_ino) != identity:
                    raise CloneError(f"Clone directory changed during scanning: {original}")
    except OSError as exc:
        raise CloneError(f"Cannot complete clone-set scan: {exc}") from exc
    return Comparison(registry, set_id, len(members))
