"""Journaled copy into a clone member followed by a propagation job."""

import os
import re
import sqlite3
import stat
import time
import uuid
from pathlib import Path
from typing import Callable

from . import clone_conflicts, clone_queue
from .clone_compare import _fingerprint, _hash_file, _member_path
from .clones import CloneError, CloneRegistry


def _schema(registry: CloneRegistry) -> None:
    clone_queue._schema(registry)
    registry.conn.execute("""
        CREATE TABLE IF NOT EXISTS clone_copies (
            id TEXT PRIMARY KEY, set_id TEXT NOT NULL REFERENCES clone_sets(id),
            drive_id TEXT NOT NULL, member_path TEXT NOT NULL,
            path TEXT NOT NULL, source_path TEXT NOT NULL, size INTEGER NOT NULL,
            digest TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('pending', 'queued'))
        )
    """)


def inspect_copy(registry: CloneRegistry, name: str, member_number: int,
                 source: Path, relative_path: str) -> tuple[sqlite3.Row, Path, Path, os.stat_result]:
    members = registry.members(name)
    if len(members) < 2:
        raise CloneError("A clone set needs at least two members.")
    if member_number < 1 or member_number > len(members):
        raise CloneError(f"Member number must be between 1 and {len(members)}.")
    member = members[member_number - 1]
    root = _member_path(member)
    clone_queue._relative(relative_path)
    source = source.expanduser()
    if source.is_symlink():
        raise CloneError(f"Symlinks are not supported: {source}")
    try:
        source = source.resolve(strict=True)
        info = source.stat(follow_symlinks=False)
    except OSError as exc:
        raise CloneError(f"Cannot access source file {source}: {exc}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise CloneError(f"Not a regular source file: {source}")
    return member, root, source, info


def _check_members(registry: CloneRegistry, set_id: str,
                   expected: tuple[tuple[str, str, str | None], ...] | None) -> None:
    if expected is None:
        return
    name = registry.conn.execute("SELECT name FROM clone_sets WHERE id=?", (set_id,)).fetchone()
    if name is None or tuple(
        (member["drive_id"], member["relative_path"], member["root"]) for member in registry.members(name["name"])
    ) != expected:
        raise CloneError("Clone membership or mappings changed since the copy preview; review it again.")


def start_copy(registry: CloneRegistry, name: str, member_number: int, source: Path,
               relative_path: str, progress: Callable[[], None] | None = None,
               expected_member: tuple[str, str] | None = None, *,
               expected_stat: os.stat_result | None = None,
               expected_members: tuple[tuple[str, str, str | None], ...] | None = None) -> str:
    """Persist the copy intent before writing to the destination."""
    if not clone_queue._SAFE_DIRECTORY_OPERATIONS:
        raise CloneError("Copying requires safe directory-relative file operations (Linux or WSL).")
    _schema(registry)
    set_id = registry.get_set(name)["id"]
    member, root, source, info = inspect_copy(registry, name, member_number, source, relative_path)
    if expected_member and (member["drive_id"], member["relative_path"]) != expected_member:
        raise CloneError("Clone membership changed since the copy preview; review the destination again.")
    if expected_stat and _fingerprint(info) != _fingerprint(expected_stat):
        raise CloneError("The source file changed since the copy preview; review it again.")
    _check_members(registry, set_id, expected_members)
    clone_conflicts.check_pending_renames(registry, set_id, relative_path, source)
    try:
        digest = _hash_file(source, info, progress)
    except OSError as exc:
        raise CloneError(f"Cannot hash source file {source}: {exc}") from exc
    if _member_path(member) != root:
        raise CloneError("Destination drive changed while reading the source.")
    copy_id = uuid.uuid4().hex
    with registry.conn:
        registry.conn.execute("BEGIN IMMEDIATE")
        _check_members(registry, set_id, expected_members)
        current = clone_queue._member(registry, set_id, member["drive_id"], member["relative_path"])
        if current["root"] != member["root"]:
            raise CloneError("Destination mapping changed while preparing the copy.")
        clone_conflicts.check_pending_renames(registry, set_id, relative_path, source)
        registry.conn.execute(
            "INSERT INTO clone_copies VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
            (copy_id, set_id, member["drive_id"], member["relative_path"],
             clone_queue._relative(relative_path).as_posix(), str(source), info.st_size, digest),
        )
    return copy_id


def _copy(registry: CloneRegistry, copy_id: str) -> sqlite3.Row:
    _schema(registry)
    if not re.fullmatch(r"[0-9a-f]{4,32}", copy_id):
        raise CloneError("Copy ID must uniquely identify a copy (at least four hexadecimal characters).")
    rows = registry.conn.execute("SELECT * FROM clone_copies WHERE id LIKE ?", (copy_id + "%",)).fetchall()
    if len(rows) != 1:
        raise CloneError("Copy ID must uniquely identify a copy (at least four hexadecimal characters).")
    return rows[0]


def copies(registry: CloneRegistry) -> list[sqlite3.Row]:
    _schema(registry)
    return registry.conn.execute(
        """SELECT c.*, s.name, m.drive_name FROM clone_copies c
           JOIN clone_sets s ON s.id=c.set_id JOIN members m ON m.set_id=c.set_id
           AND m.drive_id=c.drive_id AND m.relative_path=c.member_path ORDER BY c.rowid"""
    ).fetchall()


def describe_copy(registry: CloneRegistry, copy_id: str) -> sqlite3.Row:
    copy = _copy(registry, copy_id)
    row = registry.conn.execute(
        """SELECT c.*, s.name, m.drive_name FROM clone_copies c
           JOIN clone_sets s ON s.id=c.set_id JOIN members m ON m.set_id=c.set_id
           AND m.drive_id=c.drive_id AND m.relative_path=c.member_path WHERE c.id=?""",
        (copy["id"],),
    ).fetchone()
    if row is None:
        raise CloneError("The copy destination member no longer exists.")
    return row


def finish_copy(registry: CloneRegistry, copy_id: str, progress: Callable[[str], None] | None = None, *,
                expected_members: tuple[tuple[str, str, str | None], ...] | None = None,
                expected_directory: tuple[int, int] | None = None) -> str:
    """Finish an interrupted copy and atomically create its propagation job."""
    if not clone_queue._SAFE_DIRECTORY_OPERATIONS:
        raise CloneError("Copying requires safe directory-relative file operations (Linux or WSL).")
    copy = _copy(registry, copy_id)
    _check_members(registry, copy["set_id"], expected_members)
    if registry.conn.execute(
        "SELECT 1 FROM clone_job_cancellations WHERE job_id=?", (copy["id"],)
    ).fetchone():
        raise CloneError("This copy's propagation job was cancelled; review the copy and Jobs before continuing.")
    if copy["status"] == "queued":
        if registry.conn.execute("SELECT 1 FROM clone_jobs WHERE id=?", (copy["id"],)).fetchone() is None:
            raise CloneError("The copy is marked queued but its propagation job is missing.")
        return copy["id"]
    member = clone_queue._member(registry, copy["set_id"], copy["drive_id"], copy["member_path"])
    root = _member_path(member)
    root_info = root.stat()
    relative = clone_queue._relative(copy["path"])
    source = Path(copy["source_path"])
    registered_root = Path(member["root"]).resolve(strict=True)
    last_report = time.monotonic()

    def report_bytes(done: int, total: int) -> None:
        nonlocal last_report
        now = time.monotonic()
        if progress and now - last_report >= 5:
            progress(f"  {done:,} / {total:,} bytes checked or copied")
            last_report = now

    if progress:
        progress(f"Copying into {member['drive_name']}:{member['relative_path']}/{relative}")
    try:
        with clone_queue._directory(root, relative.parts[:-1], create=expected_directory is None) as destination_fd:
            directory_info = os.fstat(destination_fd)
            if expected_directory is not None and (directory_info.st_dev, directory_info.st_ino) != expected_directory:
                raise CloneError("The destination directory changed since the copy preview.")
            with clone_queue._directory(registered_root, (".dsync", "partials")) as partial_fd:
                clone_queue._copy_verified(source, destination_fd, relative.name, partial_fd,
                                           copy["id"] + ".partial", copy["size"], copy["digest"], report_bytes)
        if _member_path(member) != root:
            raise CloneError("Destination drive changed during copying.")
        current_root = root.stat()
        if (current_root.st_dev, current_root.st_ino) != (root_info.st_dev, root_info.st_ino):
            raise CloneError("Destination drive changed during copying.")
        destination = clone_queue._file_under(root, relative)
        directory_info = destination.parent.stat(follow_symlinks=False)
        if expected_directory is not None and (directory_info.st_dev, directory_info.st_ino) != expected_directory:
            raise CloneError("The destination directory changed during the copy; review the journal.")
        info = destination.stat(follow_symlinks=False)
        if progress:
            progress("Verifying the destination before queueing propagation...")
        last_report = time.monotonic()

        def report_verification() -> None:
            nonlocal last_report
            now = time.monotonic()
            if progress and now - last_report >= 5:
                progress("Still verifying the destination...")
                last_report = now

        if info.st_size != copy["size"] or _hash_file(destination, info, report_verification) != copy["digest"]:
            raise CloneError(f"Destination changed after copying: {destination}")
        if _member_path(member) != root:
            raise CloneError("Destination drive changed while verifying the copy.")
        final_root = root.stat()
        if ((final_root.st_dev, final_root.st_ino) != (root_info.st_dev, root_info.st_ino)
                or _fingerprint(destination.stat(follow_symlinks=False)) != _fingerprint(info)):
            raise CloneError("Destination changed while verifying the copy.")
    except OSError as exc:
        raise CloneError(f"Cannot complete copy {copy['id']}: {exc}") from exc
    with registry.conn:
        registry.conn.execute("BEGIN IMMEDIATE")
        _check_members(registry, copy["set_id"], expected_members)
        clone_queue._insert_job(registry, copy["id"], copy["set_id"], copy["drive_id"], copy["member_path"],
                                copy["path"], copy["size"], copy["digest"])
        registry.conn.execute("UPDATE clone_copies SET status='queued' WHERE id=?", (copy["id"],))
    if progress:
        progress(f"Verified the copy and queued propagation job {copy['id']}.")
    return copy["id"]
