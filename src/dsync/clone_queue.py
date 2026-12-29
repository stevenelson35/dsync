"""Durable, opt-in propagation of a known file to other clone members."""

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
import uuid
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Callable, Generator

from . import clone_conflicts
from .clone_compare import _fingerprint, _hash_file, _member_path
from .clones import CloneError, CloneRegistry

try:
    import fcntl
except ImportError:
    fcntl = None

_SAFE_DIRECTORY_OPERATIONS = hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY") and all(
    function in os.supports_dir_fd for function in (os.open, os.mkdir, os.stat, os.link, os.unlink)
) and os.link in os.supports_follow_symlinks and os.stat in os.supports_follow_symlinks


def _schema(registry: CloneRegistry) -> None:
    registry.conn.executescript("""
        CREATE TABLE IF NOT EXISTS clone_jobs (
            id TEXT PRIMARY KEY, set_id TEXT NOT NULL REFERENCES clone_sets(id),
            source_drive TEXT NOT NULL, source_member TEXT NOT NULL,
            path TEXT NOT NULL, size INTEGER NOT NULL, digest TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'file' CHECK (kind IN ('file', 'directory'))
        );
        CREATE TABLE IF NOT EXISTS clone_job_targets (
            id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES clone_jobs(id),
            drive_id TEXT NOT NULL, member_path TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('pending', 'completed')),
            UNIQUE(job_id, drive_id, member_path)
        );
        CREATE TABLE IF NOT EXISTS clone_job_cancellations (
            job_id TEXT PRIMARY KEY
        );
    """)
    columns = {row["name"] for row in registry.conn.execute("PRAGMA table_info(clone_jobs)")}
    if "kind" not in columns:
        registry.conn.execute(
            "ALTER TABLE clone_jobs ADD COLUMN kind TEXT NOT NULL DEFAULT 'file' "
            "CHECK (kind IN ('file', 'directory'))"
        )


@contextmanager
def job_lock(registry: CloneRegistry) -> Generator[None, None, None]:
    if fcntl is None:
        raise CloneError("Queued operations require file locking (Linux or WSL).")
    db_path = registry.conn.execute("PRAGMA database_list").fetchone()["file"]
    with Path(db_path + ".jobs.lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CloneError("Another clone job is running on this computer.") from exc
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def _relative(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if "\0" in value or path.is_absolute() or not path.parts or any(part in ("..", ".dsync") for part in path.parts):
        raise CloneError(f"Unsafe file path: {value!r}")
    return path


def _file_under(root: Path, relative: PurePosixPath) -> Path:
    path = root.joinpath(*relative.parts)
    if path.is_symlink():
        raise CloneError(f"Symlinks are not supported: {path}")
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(root)
        if not resolved.is_file():
            raise CloneError(f"Not a regular file: {path}")
        return resolved
    except (OSError, ValueError) as exc:
        raise CloneError(f"Cannot access file inside clone member: {path}: {exc}") from exc


def _member(registry: CloneRegistry, set_id: str, drive_id: str, relative: str) -> sqlite3.Row:
    row = registry.conn.execute(
        """SELECT m.drive_id, m.drive_name, m.relative_path, p.root
           FROM members m LEFT JOIN mounts p ON p.drive_id=m.drive_id
           WHERE m.set_id=? AND m.drive_id=? AND m.relative_path=?""",
        (set_id, drive_id, relative),
    ).fetchone()
    if row is None:
        raise CloneError("A queued clone member is no longer in the set.")
    return row


def _insert_job(registry: CloneRegistry, job_id: str, set_id: str, source_drive: str,
                source_member: str, relative: str, size: int, digest: str, *,
                kind: str = "file") -> None:
    if kind not in ("file", "directory"):
        raise CloneError("Invalid clone propagation job type.")
    members = registry.conn.execute(
        "SELECT drive_id, relative_path FROM members WHERE set_id=?", (set_id,)
    ).fetchall()
    keys = {(item["drive_id"], item["relative_path"]) for item in members}
    if len(keys) < 2 or (source_drive, source_member) not in keys:
        raise CloneError("Clone set must contain the source and at least one other member.")
    if registry.conn.execute("SELECT 1 FROM clone_job_cancellations WHERE job_id=?", (job_id,)).fetchone():
        raise CloneError(f"Job {job_id} was cancelled; it cannot be re-created.")
    clone_conflicts.check_pending_renames(registry, set_id, relative)
    registry.conn.execute(
        "INSERT INTO clone_jobs "
        "(id, set_id, source_drive, source_member, path, size, digest, kind) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (job_id, set_id, source_drive, source_member, relative, size, digest, kind),
    )
    registry.conn.executemany(
        "INSERT INTO clone_job_targets VALUES (?, ?, ?, ?, 'pending')",
        [(uuid.uuid4().hex, job_id, drive_id, member_path)
         for drive_id, member_path in sorted(keys - {(source_drive, source_member)})],
    )


def add_file(registry: CloneRegistry, name: str, member_number: int, relative_path: str,
             progress: Callable[[], None] | None = None, *,
             expected_member: tuple[str, str] | None = None, expected_digest: str | None = None,
             expected_members: tuple[tuple[str, str], ...] | None = None) -> str:
    """Remember this file's current content; do not copy it yet."""
    _schema(registry)
    set_id = registry.get_set(name)["id"]
    members = registry.members(name)
    if len(members) < 2:
        raise CloneError("A clone set needs at least two members.")
    if member_number < 1 or member_number > len(members):
        raise CloneError(f"Member number must be between 1 and {len(members)}.")
    member = members[member_number - 1]
    if expected_member is not None and (member["drive_id"], member["relative_path"]) != expected_member:
        raise CloneError("Clone membership changed since comparison; compare again.")
    root = _member_path(member)
    relative = _relative(relative_path)
    path = _file_under(root, relative)
    clone_conflicts.check_pending_renames(registry, set_id, relative.as_posix())
    info = path.stat(follow_symlinks=False)
    try:
        digest = _hash_file(path, info, progress)
    except OSError as exc:
        raise CloneError(f"Cannot read source file {path}: {exc}") from exc
    if expected_digest is not None and digest != expected_digest:
        raise CloneError("Source file changed since comparison; compare again.")
    if _member_path(member) != root:
        raise CloneError("Source drive changed while reading the file.")
    job_id = uuid.uuid4().hex
    with registry.conn:
        registry.conn.execute("BEGIN IMMEDIATE")
        if expected_members is not None:
            current = registry.conn.execute(
                "SELECT drive_id, relative_path FROM members WHERE set_id=?", (set_id,)
            ).fetchall()
            if {(row["drive_id"], row["relative_path"]) for row in current} != set(expected_members):
                raise CloneError("Clone membership changed since comparison; compare again.")
        _insert_job(registry, job_id, set_id, member["drive_id"], member["relative_path"],
                    relative.as_posix(), info.st_size, digest)
    return job_id


def jobs(registry: CloneRegistry) -> list[sqlite3.Row]:
    _schema(registry)
    return registry.conn.execute(
        """SELECT j.id, s.name, j.path, j.size, j.kind, m.drive_name AS source_name,
                  j.source_member, j.digest,
                  SUM(t.status='pending' AND c.job_id IS NULL) AS pending, COUNT(t.id) AS targets,
                  c.job_id IS NOT NULL AS cancelled
           FROM clone_jobs j JOIN clone_sets s ON s.id=j.set_id
           JOIN members m ON m.set_id=j.set_id AND m.drive_id=j.source_drive
             AND m.relative_path=j.source_member
           JOIN clone_job_targets t ON t.job_id=j.id
           LEFT JOIN clone_job_cancellations c ON c.job_id=j.id
           GROUP BY j.id
           ORDER BY CASE WHEN j.kind='directory' THEN 0 ELSE 1 END,
                    CASE WHEN j.kind='directory'
                         THEN length(j.path) - length(replace(j.path, '/', '')) ELSE 0 END,
                    j.rowid"""
    ).fetchall()


def _job(registry: CloneRegistry, job_id: str) -> sqlite3.Row:
    _schema(registry)
    if not re.fullmatch(r"[0-9a-f]{4,32}", job_id):
        raise CloneError("Job ID must uniquely identify a job (at least four hexadecimal characters).")
    rows = registry.conn.execute("SELECT * FROM clone_jobs WHERE id LIKE ?", (job_id + "%",)).fetchall()
    if len(rows) != 1:
        raise CloneError("Job ID must uniquely identify a job (at least four hexadecimal characters).")
    return rows[0]


def describe_job(registry: CloneRegistry, job_id: str) -> sqlite3.Row:
    job = _job(registry, job_id)
    row = registry.conn.execute(
        """SELECT j.*, s.name, m.drive_name AS source_name,
                  EXISTS(SELECT 1 FROM clone_job_cancellations c WHERE c.job_id=j.id) AS cancelled
           FROM clone_jobs j JOIN clone_sets s ON s.id=j.set_id
           JOIN members m ON m.set_id=j.set_id AND m.drive_id=j.source_drive
             AND m.relative_path=j.source_member WHERE j.id=?""",
        (job["id"],),
    ).fetchone()
    if row is None:
        raise CloneError("The queued source member no longer exists.")
    return row


def targets(registry: CloneRegistry, job_id: str) -> list[sqlite3.Row]:
    job = _job(registry, job_id)
    return registry.conn.execute(
        """SELECT t.id, t.job_id, t.drive_id, t.member_path,
                  CASE WHEN t.status='pending' AND c.job_id IS NOT NULL THEN 'cancelled'
                       ELSE t.status END AS status, m.drive_name, p.root FROM clone_job_targets t
           JOIN members m ON m.set_id=? AND m.drive_id=t.drive_id AND m.relative_path=t.member_path
           LEFT JOIN mounts p ON p.drive_id=t.drive_id
           LEFT JOIN clone_job_cancellations c ON c.job_id=t.job_id
           WHERE t.job_id=? ORDER BY m.drive_name, m.relative_path""",
        (job["set_id"], job["id"]),
    ).fetchall()


def cancel_job(registry: CloneRegistry, job_id: str) -> None:
    """Cancel remaining targets without removing files or completed-target history."""
    job = _job(registry, job_id)
    with registry.conn:
        registry.conn.execute("BEGIN IMMEDIATE")
        if registry.conn.execute("SELECT 1 FROM clone_job_cancellations WHERE job_id=?", (job["id"],)).fetchone():
            raise CloneError("This propagation job is already cancelled.")
        if not registry.conn.execute(
            "SELECT 1 FROM clone_job_targets WHERE job_id=? AND status='pending'", (job["id"],)
        ).fetchone():
            raise CloneError("This propagation job has no pending targets.")
        registry.conn.execute("INSERT INTO clone_job_cancellations VALUES (?)", (job["id"],))


def export_jobs(registry: CloneRegistry, path: Path) -> None:
    """Export job definitions and cancellations, not machine-specific completion status."""
    _schema(registry)
    exported = []
    for row in registry.conn.execute(
        """SELECT j.* FROM clone_jobs j WHERE NOT EXISTS
           (SELECT 1 FROM clone_job_cancellations c WHERE c.job_id=j.id) ORDER BY j.id"""
    ):
        job = dict(row)
        job["targets"] = [
            dict(target) for target in registry.conn.execute(
                "SELECT id, drive_id, member_path FROM clone_job_targets WHERE job_id=? ORDER BY id",
                (row["id"],),
            )
        ]
        exported.append(job)
    cancelled = [row["job_id"] for row in registry.conn.execute(
        "SELECT job_id FROM clone_job_cancellations ORDER BY job_id"
    )]
    with path.expanduser().open("x", encoding="utf-8") as stream:
        json.dump({"version": 3, "jobs": exported, "cancelled_jobs": cancelled}, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def import_jobs(registry: CloneRegistry, path: Path, *, accept_cancellations: bool = False) -> None:
    """Import jobs as pending; never trust a different computer's completion state."""
    _schema(registry)
    try:
        data = json.loads(path.expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CloneError(f"Cannot read job export {path}: {exc}") from exc
    if (not isinstance(data, dict) or data.get("version") not in (1, 2, 3)
            or not isinstance(data.get("jobs"), list)):
        raise CloneError("Invalid or unsupported job export.")
    cancelled = data.get("cancelled_jobs") if data["version"] in (2, 3) else []
    if (not isinstance(cancelled, list)
            or any(not isinstance(item, str) or not re.fullmatch(r"[0-9a-f]{32}", item) for item in cancelled)
            or len(set(cancelled)) != len(cancelled)):
        raise CloneError("Invalid cancellation records in job export.")
    if cancelled and not accept_cancellations:
        raise CloneError("This export contains cancellations; review it and use --accept-cancellations to import.")
    validated = []
    for item in data["jobs"]:
        if not isinstance(item, dict):
            raise CloneError("Invalid job in export.")
        values = [item.get(key) for key in ("id", "set_id", "source_drive", "source_member", "path", "size", "digest")]
        job_id, set_id, source_drive, source_member, relative, size, digest = values
        kind = item.get("kind", "file")
        if not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{32}", job_id):
            raise CloneError("Invalid job ID in export.")
        if not all(isinstance(value, str) and value for value in (set_id, source_drive, source_member, relative)):
            raise CloneError(f"Invalid source or path for job {job_id}.")
        if type(size) is not int or size < 0 or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise CloneError(f"Invalid size or digest for job {job_id}.")
        if kind not in ("file", "directory") or not isinstance(kind, str):
            raise CloneError(f"Invalid job type for job {job_id}.")
        if kind == "directory" and (size != 0 or digest != hashlib.sha256(b"").hexdigest()):
            raise CloneError(f"Invalid directory job metadata for job {job_id}.")
        _relative(relative)
        _member(registry, set_id, source_drive, source_member)
        target_data = item.get("targets")
        if not isinstance(target_data, list) or not target_data:
            raise CloneError(f"Invalid targets for job {job_id}.")
        entries = []
        for target in target_data:
            if not isinstance(target, dict):
                raise CloneError(f"Invalid target for job {job_id}.")
            target_id, drive_id, member_path = (target.get(key) for key in ("id", "drive_id", "member_path"))
            if not isinstance(target_id, str) or not re.fullmatch(r"[0-9a-f]{32}", target_id):
                raise CloneError(f"Invalid target ID for job {job_id}.")
            if not isinstance(drive_id, str) or not isinstance(member_path, str):
                raise CloneError(f"Invalid target member for job {job_id}.")
            _member(registry, set_id, drive_id, member_path)
            entries.append((target_id, job_id, drive_id, member_path))
        expected = {
            (row["drive_id"], row["relative_path"])
            for row in registry.conn.execute("SELECT drive_id, relative_path FROM members WHERE set_id=?", (set_id,))
        } - {(source_drive, source_member)}
        actual = {(entry[2], entry[3]) for entry in entries}
        if expected != actual or len(actual) != len(entries):
            raise CloneError(f"Target members do not match the clone set for job {job_id}.")
        validated.append((tuple(values), kind, entries))
    if any(values[0] in cancelled for values, _, _ in validated):
        raise CloneError("A job export cannot contain both a job and its cancellation.")
    try:
        with registry.conn:
            registry.conn.execute("BEGIN IMMEDIATE")
            registry.conn.executemany(
                "INSERT OR IGNORE INTO clone_job_cancellations VALUES (?)", [(item,) for item in cancelled]
            )
            for values, kind, entries in validated:
                if registry.conn.execute(
                    "SELECT 1 FROM clone_job_cancellations WHERE job_id=?", (values[0],)
                ).fetchone():
                    raise CloneError(f"Job {values[0]} was cancelled locally; refusing stale job export.")
                existing = registry.conn.execute(
                    "SELECT id, set_id, source_drive, source_member, path, size, digest, kind "
                    "FROM clone_jobs WHERE id=?", (values[0],)
                ).fetchone()
                if existing:
                    old_targets = registry.conn.execute(
                        "SELECT id, job_id, drive_id, member_path FROM clone_job_targets WHERE job_id=?",
                        (values[0],),
                    ).fetchall()
                    if tuple(existing) != (*values, kind) or {tuple(row) for row in old_targets} != set(entries):
                        raise CloneError(f"Conflicting local job {values[0]}.")
                    continue
                clone_conflicts.check_pending_renames(registry, values[1], values[4])
                registry.conn.execute(
                    "INSERT INTO clone_jobs "
                    "(id, set_id, source_drive, source_member, path, size, digest, kind) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (*values, kind)
                )
                registry.conn.executemany(
                    "INSERT INTO clone_job_targets VALUES (?, ?, ?, ?, 'pending')", entries
                )
    except sqlite3.IntegrityError as exc:
        raise CloneError(f"Invalid or duplicate job in export: {exc}") from exc


@contextmanager
def _directory(root: Path, parts: tuple[str, ...], *, create: bool = True) -> Generator[int, None, None]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for part in parts:
            if create:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
                else:
                    os.fsync(fd)
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _digest_stream(stream, total: int, progress: Callable[[int, int], None] | None) -> str:
    hasher = hashlib.sha256()
    checked = 0
    while block := stream.read(1024 * 1024):
        hasher.update(block)
        checked += len(block)
        if progress:
            progress(checked, total)
    return hasher.hexdigest()


def _publish_partial(dst, destination_fd: int, name: str, partial_fd: int, partial_name: str,
                     size: int, digest: str, progress: Callable[[int, int], None] | None) -> None:
    dst.flush()
    partial_info = os.fstat(dst.fileno())
    if not stat.S_ISREG(partial_info.st_mode) or partial_info.st_nlink != 1 or partial_info.st_size != size:
        raise CloneError(f"Partial file is incomplete or unsafe: {partial_name}")
    os.fsync(dst.fileno())
    dst.seek(0)
    verification_start = os.fstat(dst.fileno())
    verified = _digest_stream(dst, size, progress)
    dst.seek(0)
    verified_again = _digest_stream(dst, size, progress)
    verified_info = os.fstat(dst.fileno())
    if (verified_info.st_size != size or verified != digest or verified_again != digest
            or _fingerprint(verification_start) != _fingerprint(verified_info)):
        raise CloneError(f"Destination verification failed for {partial_name}")
    current = os.stat(partial_name, dir_fd=partial_fd, follow_symlinks=False)
    if _fingerprint(current) != _fingerprint(verified_info):
        raise CloneError(f"Partial file changed before publishing: {partial_name}")
    try:
        os.link(partial_name, name, src_dir_fd=partial_fd, dst_dir_fd=destination_fd, follow_symlinks=False)
    except FileExistsError as exc:
        raise CloneError(f"Destination appeared during copying; nothing was overwritten: {name}") from exc
    published = os.stat(name, dir_fd=destination_fd, follow_symlinks=False)
    current = os.stat(partial_name, dir_fd=partial_fd, follow_symlinks=False)
    expected_id = (verified_info.st_dev, verified_info.st_ino)
    if (published.st_dev, published.st_ino) != expected_id or (
        current.st_dev, current.st_ino
    ) != expected_id:
        raise CloneError(f"Partial or destination changed during publishing: {name}")
    os.fsync(destination_fd)
    os.unlink(partial_name, dir_fd=partial_fd)
    os.fsync(partial_fd)


def _copy_verified(source: Path, destination_fd: int, name: str, partial_fd: int, partial_name: str,
                   size: int, digest: str,
                   progress: Callable[[int, int], None] | None, *,
                   expected_partial: tuple[int, int] | None = None) -> None:
    try:
        info = os.stat(name, dir_fd=destination_fd, follow_symlinks=False)
    except FileNotFoundError:
        info = None
    if info is not None:
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            raise CloneError(f"Destination already exists with different contents: {name}")
        if expected_partial is not None and (info.st_dev, info.st_ino) != expected_partial:
            raise CloneError(f"Staged destination does not belong to this move: {name}")
        with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW,
                               dir_fd=destination_fd), "rb") as existing:
            before = os.fstat(existing.fileno())
            actual = _digest_stream(existing, size, progress)
            after = os.fstat(existing.fileno())
            current = os.stat(name, dir_fd=destination_fd, follow_symlinks=False)
            if (_fingerprint(before) != _fingerprint(info) or _fingerprint(after) != _fingerprint(before)
                    or _fingerprint(current) != _fingerprint(before)):
                raise CloneError(f"Destination changed while checking: {name}")
        if actual != digest:
            raise CloneError(f"Destination already exists with different contents: {name}")
        os.fsync(destination_fd)
        try:
            partial_info = os.stat(partial_name, dir_fd=partial_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if (partial_info.st_dev, partial_info.st_ino) == (info.st_dev, info.st_ino):
                os.unlink(partial_name, dir_fd=partial_fd)
                os.fsync(partial_fd)
        return
    flags = os.O_RDWR | os.O_NOFOLLOW
    if expected_partial is None:
        flags |= os.O_CREAT
    try:
        source_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError as exc:
        try:
            partial = os.open(partial_name, os.O_RDWR | os.O_NOFOLLOW, dir_fd=partial_fd)
        except FileNotFoundError:
            raise CloneError(f"Source is unavailable and no complete partial exists: {source}") from exc
        with os.fdopen(partial, "r+b") as dst:
            info = os.fstat(dst.fileno())
            if expected_partial is not None and (info.st_dev, info.st_ino) != expected_partial:
                raise CloneError(f"Partial file does not belong to this move: {partial_name}")
            _publish_partial(dst, destination_fd, name, partial_fd, partial_name, size, digest, progress)
        return
    with os.fdopen(source_fd, "rb") as src:
        before = os.fstat(src.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size != size:
            raise CloneError(f"Source file changed: {source}")
        with os.fdopen(os.open(partial_name, flags, 0o600, dir_fd=partial_fd), "r+b") as dst:
            partial_info = os.fstat(dst.fileno())
            if (not stat.S_ISREG(partial_info.st_mode) or partial_info.st_nlink != 1 or partial_info.st_size > size
                    or (expected_partial is not None
                        and (partial_info.st_dev, partial_info.st_ino) != expected_partial)):
                raise CloneError(f"Unsafe or invalid partial file: {partial_name}")
            hasher = hashlib.sha256()
            remaining = partial_info.st_size
            while remaining:
                block = src.read(min(1024 * 1024, remaining))
                if not block or dst.read(len(block)) != block:
                    raise CloneError(f"Partial file does not match the source: {partial_name}")
                hasher.update(block)
                remaining -= len(block)
                if progress:
                    progress(src.tell(), size)
            while block := src.read(1024 * 1024):
                dst.write(block)
                hasher.update(block)
                if progress:
                    progress(src.tell(), size)
            if hasher.hexdigest() != digest or _fingerprint(os.fstat(src.fileno())) != _fingerprint(before):
                raise CloneError(f"Source file changed since the job was queued: {source}")
            _publish_partial(dst, destination_fd, name, partial_fd, partial_name, size, digest, progress)


def apply_job(registry: CloneRegistry, job_id: str,
              progress: Callable[[str], None] | None = None) -> int:
    if not _SAFE_DIRECTORY_OPERATIONS:
        raise CloneError("Queued copying requires safe directory-relative file operations (Linux or WSL).")
    job = _job(registry, job_id)
    if registry.conn.execute("SELECT 1 FROM clone_job_cancellations WHERE job_id=?", (job["id"],)).fetchone():
        raise CloneError("This propagation job has been cancelled.")
    source_member = _member(registry, job["set_id"], job["source_drive"], job["source_member"])
    source_root = _member_path(source_member)
    source_info = source_root.stat()
    relative = _relative(job["path"])
    if job["kind"] not in ("file", "directory"):
        raise CloneError("Invalid queued propagation job type.")
    if job["kind"] == "directory":
        if job["size"] != 0 or job["digest"] != hashlib.sha256(b"").hexdigest():
            raise CloneError("Invalid queued directory metadata.")
        try:
            with _directory(source_root, relative.parts, create=False) as source_fd:
                source_directory_info = os.fstat(source_fd)
            for target in targets(registry, job["id"]):
                if target["status"] != "pending":
                    continue
                member = _member(registry, job["set_id"], target["drive_id"], target["member_path"])
                try:
                    target_root = _member_path(member)
                except CloneError as exc:
                    if progress:
                        progress(f"Pending {target['drive_name']}: {exc}")
                    continue
                if target_root == source_root or target_root in source_root.parents or source_root in target_root.parents:
                    raise CloneError("Source and destination clone directories overlap.")
                target_info = target_root.stat()
                if progress:
                    progress(f"Creating directory on {target['drive_name']}:{target['member_path']}/{relative}")
                with _directory(target_root, relative.parts[:-1], create=False) as parent_fd:
                    try:
                        os.mkdir(relative.parts[-1], dir_fd=parent_fd)
                    except FileExistsError:
                        pass
                    else:
                        os.fsync(parent_fd)
                    target_directory_fd = os.open(
                        relative.parts[-1], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=parent_fd,
                    )
                    try:
                        target_directory_info = os.fstat(target_directory_fd)
                    finally:
                        os.close(target_directory_fd)
                current_target_info = target_root.stat()
                current_source_info = source_root.stat()
                if (_member_path(member) != target_root or _member_path(source_member) != source_root
                        or (current_target_info.st_dev, current_target_info.st_ino) !=
                        (target_info.st_dev, target_info.st_ino)
                        or (current_source_info.st_dev, current_source_info.st_ino) !=
                        (source_info.st_dev, source_info.st_ino)):
                    raise CloneError("A drive changed during directory creation; verify before retrying.")
                with _directory(source_root, relative.parts, create=False) as source_fd:
                    if _fingerprint(os.fstat(source_fd)) != _fingerprint(source_directory_info):
                        raise CloneError(f"Source directory changed during propagation: {source_root / relative}")
                with _directory(target_root, relative.parts, create=False) as target_fd:
                    current_directory_info = os.fstat(target_fd)
                    if (current_directory_info.st_dev, current_directory_info.st_ino) != (
                        target_directory_info.st_dev, target_directory_info.st_ino
                    ):
                        raise CloneError(f"Destination directory changed during propagation: {target_root / relative}")
                with registry.conn:
                    registry.conn.execute(
                        "UPDATE clone_job_targets SET status='completed' WHERE id=?", (target["id"],)
                    )
                if progress:
                    progress(f"Verified directory on {target['drive_name']}:{target['member_path']}/{relative}")
        except OSError as exc:
            raise CloneError(f"Cannot create queued directory {relative}: {exc}") from exc
        return registry.conn.execute(
            "SELECT COUNT(*) FROM clone_job_targets WHERE job_id=? AND status='pending'", (job["id"],)
        ).fetchone()[0]
    source = _file_under(source_root, relative)
    if progress:
        progress("Verifying queued source file...")
    last_source_report = time.monotonic()

    def report_source() -> None:
        nonlocal last_source_report
        now = time.monotonic()
        if progress and now - last_source_report >= 5:
            progress("Still verifying queued source file...")
            last_source_report = now

    try:
        source_file_info = source.stat(follow_symlinks=False)
        if (source_file_info.st_size != job["size"]
                or _hash_file(source, source_file_info, report_source) != job["digest"]):
            raise CloneError(f"Source file changed since the job was queued: {source}")
    except OSError as exc:
        raise CloneError(f"Cannot verify queued source file {source}: {exc}") from exc
    for target in targets(registry, job["id"]):
        if target["status"] != "pending":
            continue
        member = _member(registry, job["set_id"], target["drive_id"], target["member_path"])
        try:
            target_root = _member_path(member)
        except CloneError as exc:
            if progress:
                progress(f"Pending {target['drive_name']}: {exc}")
            continue
        if target_root == source_root or target_root in source_root.parents or source_root in target_root.parents:
            raise CloneError("Source and destination clone directories overlap.")
        target_info = target_root.stat()
        if progress:
            progress(f"Copying to {target['drive_name']}:{target['member_path']}/{relative}")
        try:
            registered_root = Path(member["root"]).resolve(strict=True)
            last_report = time.monotonic()

            def report_bytes(done: int, total: int) -> None:
                nonlocal last_report
                now = time.monotonic()
                if progress and now - last_report >= 5:
                    progress(f"  {done:,} / {total:,} bytes checked or copied")
                    last_report = now

            with _directory(target_root, relative.parts[:-1]) as destination_fd:
                with _directory(registered_root, (".dsync", "partials")) as partial_fd:
                    _copy_verified(source, destination_fd, relative.name, partial_fd,
                                   target["id"] + ".partial", job["size"], job["digest"], report_bytes)
            if _member_path(member) != target_root or _member_path(source_member) != source_root:
                raise CloneError("A drive changed during copying; verify the destination before retrying.")
            current_target, current_source = target_root.stat(), source_root.stat()
            if ((current_target.st_dev, current_target.st_ino) != (target_info.st_dev, target_info.st_ino)
                    or (current_source.st_dev, current_source.st_ino) != (source_info.st_dev, source_info.st_ino)):
                raise CloneError("A drive changed during copying; verify the destination before retrying.")
            if _fingerprint(source.stat(follow_symlinks=False)) != _fingerprint(source_file_info):
                raise CloneError(f"Source file changed during copying: {source}")
        except OSError as exc:
            raise CloneError(f"Cannot copy to {target['drive_name']}: {exc}") from exc
        with registry.conn:
            registry.conn.execute("UPDATE clone_job_targets SET status='completed' WHERE id=?", (target["id"],))
        if progress:
            progress(f"Verified {target['drive_name']}:{target['member_path']}/{relative}")
    return registry.conn.execute(
        "SELECT COUNT(*) FROM clone_job_targets WHERE job_id=? AND status='pending'", (job["id"],)
    ).fetchone()[0]
