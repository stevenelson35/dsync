"""Journaled, no-overwrite file renames across clone members."""

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
import uuid
import errno
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Callable, Generator

from . import clone_conflicts, clone_copy, clone_queue
from .clone_compare import _fingerprint, _member_path
from .clones import CloneError, CloneRegistry, _check_registry_path
from .safe_fs import rename_noreplace


def _schema(registry: CloneRegistry) -> None:
    clone_copy._schema(registry)
    registry.conn.executescript("""
        CREATE TABLE IF NOT EXISTS clone_file_renames (
            id TEXT PRIMARY KEY, set_id TEXT NOT NULL REFERENCES clone_sets(id),
            source_drive TEXT NOT NULL, source_member TEXT NOT NULL,
            old_path TEXT NOT NULL, new_path TEXT NOT NULL,
            size INTEGER NOT NULL, digest TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('local_pending', 'queued'))
        );
        CREATE TABLE IF NOT EXISTS clone_file_rename_targets (
            id TEXT PRIMARY KEY, rename_id TEXT NOT NULL REFERENCES clone_file_renames(id),
            drive_id TEXT NOT NULL, member_path TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('pending', 'completed')),
            UNIQUE(rename_id, drive_id, member_path)
        );
    """)


def _relative(value: str) -> PurePosixPath:
    path = clone_queue._relative(value)
    if any(part.casefold() == ".dsync" for part in path.parts):
        raise CloneError(f"Unsafe file path: {value!r}")
    return path


def _new_path(old: PurePosixPath, name: str) -> PurePosixPath:
    if not name or name in (".", "..") or "/" in name or "\0" in name or name.casefold() == ".dsync":
        raise CloneError("Enter one new file name outside dsync metadata.")
    if name == old.name:
        raise CloneError("The new name must differ from the current name.")
    return old.with_name(name)


def _move_path(old: PurePosixPath, destination: str) -> PurePosixPath:
    new = _relative(destination)
    if new == old:
        raise CloneError("The destination must differ from the current path.")
    return new


def _intersects(left: PurePosixPath, right: PurePosixPath) -> bool:
    return left == right or left in right.parents or right in left.parents


def _check_other_sets(registry: CloneRegistry, set_id: str, members: list[sqlite3.Row],
                      old: PurePosixPath, new: PurePosixPath) -> None:
    for index, member in enumerate(members):
        for other in members[:index]:
            if member["root"] and other["root"]:
                left = (Path(member["root"]) / member["relative_path"]).resolve()
                right = (Path(other["root"]) / other["relative_path"]).resolve()
                if left == right or left in right.parents or right in left.parents:
                    raise CloneError("Clone member directories overlap; rename is unsafe.")
    others = registry.conn.execute(
        """SELECT m.drive_id, m.relative_path, p.root FROM members m
           LEFT JOIN mounts p ON p.drive_id=m.drive_id WHERE m.set_id != ?""", (set_id,)
    ).fetchall()
    for member in members:
        for other in others:
            for path in (old, new):
                drive_path = PurePosixPath(member["relative_path"]) / path
                other_path = PurePosixPath(other["relative_path"])
                if member["drive_id"] == other["drive_id"] and _intersects(drive_path, other_path):
                    raise CloneError("This path also belongs to another clone set; rename is not supported.")
                if member["root"] and other["root"]:
                    absolute = (Path(member["root"]) / member["relative_path"] / path).resolve()
                    other_absolute = (Path(other["root"]) / other["relative_path"]).resolve()
                    if absolute == other_absolute or other_absolute in absolute.parents or absolute in other_absolute.parents:
                        raise CloneError("This path also belongs to another clone set; rename is not supported.")


def _check_pending(registry: CloneRegistry, set_id: str, members: list[sqlite3.Row],
                   old: PurePosixPath, new: PurePosixPath, *, exclude: str | None = None,
                   exclude_deletion: str | None = None, exclude_directory: str | None = None,
                   exclude_directory_deletion: str | None = None) -> None:
    affected = (old, new)
    for path in affected:
        clone_conflicts.check_pending_deletions(registry, set_id, path.as_posix(), exclude=exclude_deletion)
        clone_conflicts.check_pending_directory_deletions(
            registry, set_id, path.as_posix(), exclude=exclude_directory_deletion
        )
        clone_conflicts.check_pending_directory_renames(registry, set_id, path.as_posix(), exclude=exclude_directory)
        for member in members:
            if member["root"]:
                clone_conflicts.check_pending_local_moves(
                    registry, Path(member["root"]) / member["relative_path"] / path, is_directory=True
                )
    copy_jobs = registry.conn.execute(
        """SELECT j.path FROM clone_jobs j WHERE j.set_id=? AND NOT EXISTS
           (SELECT 1 FROM clone_job_cancellations c WHERE c.job_id=j.id) AND EXISTS
           (SELECT 1 FROM clone_job_targets t WHERE t.job_id=j.id AND t.status='pending')""", (set_id,)
    )
    if any(_intersects(_relative(row["path"]), path) for row in copy_jobs for path in affected):
        raise CloneError("A pending propagation job references this path; resolve it before renaming.")
    pending_copies = registry.conn.execute(
        "SELECT set_id, path, source_path FROM clone_copies WHERE status='pending'"
    ).fetchall()
    for row in pending_copies:
        if row["set_id"] == set_id and any(_intersects(_relative(row["path"]), path) for path in affected):
            raise CloneError("A pending copy references this path; resolve it before renaming.")
        if any(not member["root"] for member in members):
            raise CloneError("Cannot check pending copy sources while a clone member is unmapped.")
        if clone_conflicts.source_matches(members, affected, Path(row["source_path"])):
            raise CloneError("A pending copy references this path; resolve it before renaming.")
    renames = registry.conn.execute(
        """SELECT r.id, r.old_path, r.new_path FROM clone_file_renames r WHERE r.set_id=?
           AND (r.status='local_pending' OR EXISTS
                (SELECT 1 FROM clone_file_rename_targets t WHERE t.rename_id=r.id AND t.status='pending')
                OR NOT EXISTS (SELECT 1 FROM clone_file_rename_targets t WHERE t.rename_id=r.id))""",
        (set_id,),
    )
    if any(row["id"] != exclude and _intersects(_relative(row[key]), path)
           for row in renames for key in ("old_path", "new_path") for path in affected):
        raise CloneError("A pending rename references this path; resolve it before renaming.")


@contextmanager
def _parent(root: Path, parts: tuple[str, ...]) -> Generator[int, None, None]:
    if not (hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY")
            and os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd):
        raise CloneError("Safe file renaming requires Linux or WSL.")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for part in parts:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _stat_at(fd: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _check_parent(root: Path, parts: tuple[str, ...], fd: int) -> None:
    with _parent(root, parts) as current_fd:
        expected = os.fstat(fd)
        current = os.fstat(current_fd)
        if (expected.st_dev, expected.st_ino) != (current.st_dev, current.st_ino):
            raise CloneError("The file's parent directory changed during the operation.")


def _hash_at(fd: int, name: str, progress: Callable[[], None] | None = None) -> tuple[os.stat_result, str]:
    file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(file_fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise CloneError(f"Not a regular file: {name}")
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
            if progress:
                progress()
        after = os.fstat(stream.fileno())
        current = _stat_at(fd, name)
        if current is None or _fingerprint(before) != _fingerprint(after) or (
            _fingerprint(before) != _fingerprint(current)
        ):
            raise CloneError(f"File changed while verifying: {name}")
    return before, digest.hexdigest()


def _cross_filesystem_move(root: Path, old: PurePosixPath, new: PurePosixPath, rename_id: str,
                           size: int, digest: str, progress: Callable[[], None] | None = None) -> bool:
    """Copy, verify, and publish a move across filesystems before unlinking the source."""
    partial_name = f".dsync-move-{rename_id}.partial"
    with _parent(root, old.parts[:-1]) as old_fd, _parent(root, new.parts[:-1]) as new_fd:
        old_info = _stat_at(old_fd, old.name)
        new_info = _stat_at(new_fd, new.name)
        if old_info is not None and new_info is not None:
            old_verified, old_digest = _hash_at(old_fd, old.name, progress)
            new_verified, new_digest = _hash_at(new_fd, new.name, progress)
            if (old_verified.st_size != size or new_verified.st_size != size
                    or old_digest != digest or new_digest != digest):
                raise CloneError(f"Both move names exist with differing contents: {old} and {new}")
            os.unlink(old.name, dir_fd=old_fd)
            os.fsync(old_fd)
            return True
        if new_info is not None:
            new_verified, new_digest = _hash_at(new_fd, new.name, progress)
            if new_verified.st_size != size or new_digest != digest:
                raise CloneError(f"The published destination differs from the queued move: {new}")
            if old_info is not None:
                os.unlink(old.name, dir_fd=old_fd)
                os.fsync(old_fd)
            return True
        clone_queue._copy_verified(
            root / old, new_fd, new.name, new_fd, partial_name, size, digest,
            lambda done, total: progress() if progress else None,
        )
        if _stat_at(new_fd, new.name) is None:
            raise CloneError(f"The cross-filesystem destination was not published: {new}")
        if _stat_at(old_fd, old.name) is not None:
            os.unlink(old.name, dir_fd=old_fd)
            os.fsync(old_fd)
        _check_parent(root, old.parts[:-1], old_fd)
        _check_parent(root, new.parts[:-1], new_fd)
        return True


def _rename_one(root: Path, old: PurePosixPath, new: PurePosixPath, size: int, digest: str,
                progress: Callable[[], None] | None = None, *,
                expected_destination: tuple[int, int] | None = None,
                rename_id: str | None = None) -> bool:
    """Rename one matching file, or accept an already-completed matching rename."""
    root_info = root.stat()
    renamed = False
    try:
        with _parent(root, old.parts[:-1]) as old_fd, _parent(root, new.parts[:-1]) as new_fd:
            destination_info = os.fstat(new_fd)
            if expected_destination is not None and (
                destination_info.st_dev, destination_info.st_ino
            ) != expected_destination:
                raise CloneError("The destination directory changed since the preview; review the pending job.")
            old_info, new_info = _stat_at(old_fd, old.name), _stat_at(new_fd, new.name)
            if old_info is not None and new_info is not None:
                raise CloneError(f"Both names exist; nothing was overwritten: {old} and {new}")
            if old_info is None and new_info is None:
                return False
            name = old.name if old_info is not None else new.name
            before, actual = _hash_at(old_fd if old_info is not None else new_fd, name, progress)
            if before.st_size != size or actual != digest:
                raise CloneError(f"File contents differ from the queued rename: {name}")
            _check_parent(root, old.parts[:-1], old_fd)
            _check_parent(root, new.parts[:-1], new_fd)
            if old_info is not None:
                current = _stat_at(old_fd, old.name)
                if current is None or _fingerprint(current) != _fingerprint(before):
                    raise CloneError(f"File changed before renaming: {old}")
                try:
                    rename_noreplace(old_fd, old.name, new.name, destination_fd=new_fd)
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise
                    old_dev = os.fstat(old_fd).st_dev
                    new_dev = os.fstat(new_fd).st_dev
                    if old_dev == new_dev or rename_id is None:
                        raise
                    return _cross_filesystem_move(
                        root, old, new, rename_id, size, digest, progress
                    )
                renamed = True
                after = _stat_at(new_fd, new.name)
                if after is None or (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
                    raise CloneError("The renamed file changed during the operation.")
                verified, actual = _hash_at(new_fd, new.name, progress)
                if verified.st_size != size or actual != digest:
                    raise CloneError("The renamed file changed during verification.")
            os.fsync(old_fd)
            if old.parts[:-1] != new.parts[:-1]:
                os.fsync(new_fd)
            _check_parent(root, old.parts[:-1], old_fd)
            _check_parent(root, new.parts[:-1], new_fd)
            current_root = root.stat()
            if (current_root.st_dev, current_root.st_ino) != (root_info.st_dev, root_info.st_ino):
                raise CloneError("The clone directory changed during renaming.")
            return True
    except FileNotFoundError as exc:
        if not renamed:
            return False
        raise CloneError(f"Cannot rename {old}: {exc}. The rename may have completed; "
                         "review both names before retrying.") from exc
    except (OSError, CloneError) as exc:
        outcome = " The rename may have completed; review both names before retrying." if renamed else ""
        raise CloneError(f"Cannot rename {old}: {exc}.{outcome}") from exc


def _rename(registry: CloneRegistry, rename_id: str) -> sqlite3.Row:
    _schema(registry)
    if not re.fullmatch(r"[0-9a-f]{4,32}", rename_id):
        raise CloneError("Rename ID must uniquely identify a rename (at least four hexadecimal characters).")
    rows = registry.conn.execute("SELECT * FROM clone_file_renames WHERE id LIKE ?", (rename_id + "%",)).fetchall()
    if len(rows) != 1:
        raise CloneError("Rename ID must uniquely identify a rename (at least four hexadecimal characters).")
    return rows[0]


def _validate_targets(registry: CloneRegistry, rename: sqlite3.Row, members: list[sqlite3.Row]) -> None:
    source = (rename["source_drive"], rename["source_member"])
    keys = {(member["drive_id"], member["relative_path"]) for member in members}
    targets = registry.conn.execute(
        "SELECT drive_id, member_path FROM clone_file_rename_targets WHERE rename_id=?", (rename["id"],)
    ).fetchall()
    if (len(keys) < 2 or source not in keys
            or keys - {source} != {(target["drive_id"], target["member_path"]) for target in targets}):
        raise CloneError("Clone membership changed since the rename was queued; review the job.")


def inspect_file_rename(registry: CloneRegistry, name: str, member_number: int, path: str,
                        new_name: str) -> tuple[sqlite3.Row, Path, os.stat_result]:
    """Validate a rename preview without modifying the filesystem or recording a job."""
    old = _relative(path)
    member, root, info, _ = _inspect_change(registry, name, member_number, old, _new_path(old, new_name))
    return member, root, info


def inspect_file_move(registry: CloneRegistry, name: str, member_number: int, path: str,
                      destination: str) -> tuple[sqlite3.Row, Path, os.stat_result, os.stat_result]:
    """Validate a move preview and capture the destination directory identity."""
    old = _relative(path)
    return _inspect_change(registry, name, member_number, old, _move_path(old, destination))


def _inspect_change(registry: CloneRegistry, name: str, member_number: int, old: PurePosixPath,
                    new: PurePosixPath) -> tuple[sqlite3.Row, Path, os.stat_result, os.stat_result]:
    _schema(registry)
    set_id = registry.get_set(name)["id"]
    members = registry.members(name)
    if len(members) < 2:
        raise CloneError("A clone set needs at least two members.")
    if member_number < 1 or member_number > len(members):
        raise CloneError(f"Member number must be between 1 and {len(members)}.")
    _check_other_sets(registry, set_id, members, old, new)
    _check_pending(registry, set_id, members, old, new)
    member = members[member_number - 1]
    root = _member_path(member)
    _check_registry_path(registry, root / old, False)
    _check_registry_path(registry, root / new, False)
    root_info = root.stat()
    try:
        with _parent(root, old.parts[:-1]) as old_fd, _parent(root, new.parts[:-1]) as new_fd:
            if _stat_at(new_fd, new.name) is not None:
                raise CloneError(f"Destination already exists; nothing was overwritten: {new}")
            info = _stat_at(old_fd, old.name)
            if info is None or not stat.S_ISREG(info.st_mode):
                raise CloneError(f"Not a regular file: {old}")
            destination_info = os.fstat(new_fd)
            _check_parent(root, old.parts[:-1], old_fd)
            _check_parent(root, new.parts[:-1], new_fd)
        current_root = root.stat()
        if (_member_path(member) != root or
                (current_root.st_dev, current_root.st_ino) != (root_info.st_dev, root_info.st_ino)):
            raise CloneError("Source drive changed while inspecting the file.")
    except OSError as exc:
        raise CloneError(f"Cannot inspect source file: {exc}") from exc
    return member, root, info, destination_info


def start_file_rename(registry: CloneRegistry, name: str, member_number: int, path: str, new_name: str,
                      progress: Callable[[], None] | None = None, *,
                      expected_member: tuple[str, str] | None = None,
                      expected_stat: os.stat_result | None = None,
                      expected_members: tuple[tuple[str, str, str | None], ...] | None = None) -> str:
    """Persist the rename and pending target definitions before changing any file."""
    old = _relative(path)
    return _start_change(registry, name, member_number, old, _new_path(old, new_name), progress,
                         expected_member=expected_member, expected_stat=expected_stat,
                         expected_members=expected_members)


def start_file_move(registry: CloneRegistry, name: str, member_number: int, path: str, destination: str,
                    progress: Callable[[], None] | None = None, *,
                    expected_member: tuple[str, str] | None = None,
                    expected_stat: os.stat_result | None = None,
                    expected_members: tuple[tuple[str, str, str | None], ...] | None = None,
                    expected_destination: os.stat_result | None = None) -> str:
    """Persist a move and pending target definitions before changing any file."""
    old = _relative(path)
    return _start_change(registry, name, member_number, old, _move_path(old, destination), progress,
                         expected_member=expected_member, expected_stat=expected_stat,
                         expected_members=expected_members, expected_destination=expected_destination)


def _start_change(registry: CloneRegistry, name: str, member_number: int, old: PurePosixPath,
                  new: PurePosixPath, progress: Callable[[], None] | None, *,
                  expected_member: tuple[str, str] | None, expected_stat: os.stat_result | None,
                  expected_members: tuple[tuple[str, str, str | None], ...] | None,
                  expected_destination: os.stat_result | None = None) -> str:
    member, root, inspected, destination_info = _inspect_change(registry, name, member_number, old, new)
    if expected_member and (member["drive_id"], member["relative_path"]) != expected_member:
        raise CloneError("Clone membership changed since the rename preview; preview it again.")
    if expected_stat and _fingerprint(inspected) != _fingerprint(expected_stat):
        raise CloneError("The selected file changed since the rename preview; preview it again.")
    set_id = registry.get_set(name)["id"]
    members = registry.members(name)
    if expected_members is not None and tuple(
        (m["drive_id"], m["relative_path"], m["root"]) for m in members
    ) != expected_members:
        raise CloneError("Clone membership or mappings changed since the rename preview; preview it again.")
    if expected_destination is not None and (
        destination_info.st_dev, destination_info.st_ino
    ) != (expected_destination.st_dev, expected_destination.st_ino):
        raise CloneError("The destination directory changed since the preview; preview it again.")
    root_info = root.stat()
    try:
        with _parent(root, old.parts[:-1]) as old_fd, _parent(root, new.parts[:-1]) as new_fd:
            current_destination = os.fstat(new_fd)
            if (current_destination.st_dev, current_destination.st_ino) != (
                destination_info.st_dev, destination_info.st_ino
            ):
                raise CloneError("The destination directory changed during verification.")
            if _stat_at(new_fd, new.name) is not None:
                raise CloneError(f"Destination already exists; nothing was overwritten: {new}")
            info, digest = _hash_at(old_fd, old.name, progress)
            if _fingerprint(info) != _fingerprint(inspected):
                raise CloneError("The selected file changed since inspection; preview it again.")
            _check_parent(root, old.parts[:-1], old_fd)
            _check_parent(root, new.parts[:-1], new_fd)
        current_root = root.stat()
        if (_member_path(member) != root or
                (current_root.st_dev, current_root.st_ino) != (root_info.st_dev, root_info.st_ino)):
            raise CloneError("Source drive changed while verifying the file.")
    except OSError as exc:
        raise CloneError(f"Cannot verify source file: {exc}") from exc
    rename_id = uuid.uuid4().hex
    expected_keys = {(m["drive_id"], m["relative_path"]) for m in members}
    source_key = (member["drive_id"], member["relative_path"])
    if len(expected_keys) < 2 or source_key not in expected_keys:
        raise CloneError("Clone membership changed during preview; compare again.")
    with registry.conn:
        registry.conn.execute("BEGIN IMMEDIATE")
        current_members = registry.members(name)
        if {(m["drive_id"], m["relative_path"]) for m in current_members} != expected_keys:
            raise CloneError("Clone membership changed during preview; compare again.")
        if expected_members is not None and tuple(
            (m["drive_id"], m["relative_path"], m["root"]) for m in current_members
        ) != expected_members:
            raise CloneError("Clone membership or mappings changed since the rename preview; preview it again.")
        if next(m["root"] for m in current_members if (m["drive_id"], m["relative_path"]) == source_key) != member["root"]:
            raise CloneError("Source drive mapping changed during preview; compare again.")
        _check_other_sets(registry, set_id, current_members, old, new)
        _check_pending(registry, set_id, current_members, old, new)
        registry.conn.execute(
            "INSERT INTO clone_file_renames VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'local_pending')",
            (rename_id, set_id, member["drive_id"], member["relative_path"],
             old.as_posix(), new.as_posix(), info.st_size, digest),
        )
        registry.conn.executemany(
            "INSERT INTO clone_file_rename_targets VALUES (?, ?, ?, ?, 'pending')",
            [(uuid.uuid4().hex, rename_id, m["drive_id"], m["relative_path"])
             for m in current_members if (m["drive_id"], m["relative_path"]) != (
                 member["drive_id"], member["relative_path"]
             )],
        )
    return rename_id


def finish_file_rename(registry: CloneRegistry, rename_id: str,
                       progress: Callable[[], None] | None = None, *,
                       expected_destination: tuple[int, int] | None = None) -> str:
    """Finish the original rename; a retry accepts a matching already-renamed file."""
    rename = _rename(registry, rename_id)
    with registry.conn:
        registry.conn.execute("BEGIN IMMEDIATE")
        rename = registry.conn.execute("SELECT * FROM clone_file_renames WHERE id=?", (rename["id"],)).fetchone()
        if rename["status"] == "queued":
            return rename["id"]
        member = clone_queue._member(registry, rename["set_id"], rename["source_drive"], rename["source_member"])
        root = _member_path(member)
        members = registry.members(registry.conn.execute("SELECT name FROM clone_sets WHERE id=?",
                                                         (rename["set_id"],)).fetchone()["name"])
        old, new = _relative(rename["old_path"]), _relative(rename["new_path"])
        _check_registry_path(registry, root / old, False)
        _check_registry_path(registry, root / new, False)
        _validate_targets(registry, rename, members)
        _check_other_sets(registry, rename["set_id"], members, old, new)
        _check_pending(registry, rename["set_id"], members, old, new, exclude=rename["id"])
        if not _rename_one(root, old, new, rename["size"], rename["digest"], progress,
                           expected_destination=expected_destination, rename_id=rename["id"]):
            raise CloneError("The original, destination, or a required directory is missing.")
        if _member_path(member) != root:
            raise CloneError("Source drive changed during renaming; review both names before retrying.")
        registry.conn.execute("UPDATE clone_file_renames SET status='queued' WHERE id=?", (rename["id"],))
    return rename["id"]


def renames(registry: CloneRegistry) -> list[sqlite3.Row]:
    _schema(registry)
    return registry.conn.execute(
        """SELECT r.*, s.name, m.drive_name AS source_name,
                  SUM(t.status='pending') AS pending, COUNT(t.id) AS targets
           FROM clone_file_renames r JOIN clone_sets s ON s.id=r.set_id
           LEFT JOIN members m ON m.set_id=r.set_id AND m.drive_id=r.source_drive
             AND m.relative_path=r.source_member
           LEFT JOIN clone_file_rename_targets t ON t.rename_id=r.id
           GROUP BY r.id ORDER BY r.rowid"""
    ).fetchall()


def describe_rename(registry: CloneRegistry, rename_id: str) -> sqlite3.Row:
    rename = _rename(registry, rename_id)
    result = registry.conn.execute(
        """SELECT r.*, s.name, m.drive_name AS source_name, p.root AS source_root
           FROM clone_file_renames r JOIN clone_sets s ON s.id=r.set_id
           LEFT JOIN members m ON m.set_id=r.set_id AND m.drive_id=r.source_drive
             AND m.relative_path=r.source_member
           LEFT JOIN mounts p ON p.drive_id=r.source_drive WHERE r.id=?""",
        (rename["id"],),
    ).fetchone()
    if result is None:
        raise CloneError("The clone set for this rename no longer exists.")
    return result


def validate_rename_members(registry: CloneRegistry, rename_id: str) -> None:
    rename = describe_rename(registry, rename_id)
    _validate_targets(registry, rename, registry.members(rename["name"]))


def targets(registry: CloneRegistry, rename_id: str) -> list[sqlite3.Row]:
    rename = _rename(registry, rename_id)
    return registry.conn.execute(
        """SELECT t.*, m.drive_name, p.root FROM clone_file_rename_targets t
           LEFT JOIN members m ON m.set_id=? AND m.drive_id=t.drive_id AND m.relative_path=t.member_path
           LEFT JOIN mounts p ON p.drive_id=t.drive_id
           WHERE t.rename_id=? ORDER BY m.drive_name, m.relative_path""",
        (rename["set_id"], rename["id"]),
    ).fetchall()


def export_renames(registry: CloneRegistry, path: Path) -> None:
    """Export completed source renames without local target completion state."""
    _schema(registry)
    jobs = []
    with registry.conn:
        registry.conn.execute("BEGIN")
        for row in registry.conn.execute("SELECT * FROM clone_file_renames ORDER BY id"):
            if row["status"] != "queued":
                raise CloneError("Finish all local-pending renames before exporting rename jobs.")
            name = registry.conn.execute(
                "SELECT name FROM clone_sets WHERE id=?", (row["set_id"],)
            ).fetchone()["name"]
            _validate_targets(registry, row, registry.members(name))
            job = {key: row[key] for key in (
                "id", "set_id", "source_drive", "source_member", "old_path", "new_path", "size", "digest"
            )}
            job["targets"] = [
                dict(target) for target in registry.conn.execute(
                    """SELECT id, drive_id, member_path FROM clone_file_rename_targets
                       WHERE rename_id=? ORDER BY id""", (row["id"],)
                )
            ]
            jobs.append(job)
    with path.expanduser().open("x", encoding="utf-8") as stream:
        json.dump({"version": 1, "renames": jobs}, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def import_renames(registry: CloneRegistry, path: Path) -> None:
    """Import rename definitions as pending without trusting remote completion state."""
    _schema(registry)
    try:
        data = json.loads(path.expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CloneError(f"Cannot read rename export {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("renames"), list):
        raise CloneError("Invalid or unsupported rename export.")
    validated = []
    for item in data["renames"]:
        if not isinstance(item, dict):
            raise CloneError("Invalid rename in export.")
        values = tuple(item.get(key) for key in (
            "id", "set_id", "source_drive", "source_member", "old_path", "new_path", "size", "digest"
        ))
        rename_id, set_id, drive_id, member_path, old_value, new_value, size, digest = values
        if not isinstance(rename_id, str) or not re.fullmatch(r"[0-9a-f]{32}", rename_id):
            raise CloneError("Invalid rename ID in export.")
        if not all(isinstance(value, str) and value for value in (set_id, drive_id, member_path, old_value, new_value)):
            raise CloneError(f"Invalid source or path for rename {rename_id}.")
        if type(size) is not int or size < 0 or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise CloneError(f"Invalid size or digest for rename {rename_id}.")
        old, new = _relative(old_value), _relative(new_value)
        if old.as_posix() != old_value or new.as_posix() != new_value or old == new:
            raise CloneError(f"Invalid paths for rename {rename_id}.")
        target_data = item.get("targets")
        if not isinstance(target_data, list) or not target_data:
            raise CloneError(f"Invalid targets for rename {rename_id}.")
        entries = []
        for target in target_data:
            if not isinstance(target, dict):
                raise CloneError(f"Invalid target for rename {rename_id}.")
            target_id, target_drive, target_member = (target.get(key) for key in ("id", "drive_id", "member_path"))
            if not isinstance(target_id, str) or not re.fullmatch(r"[0-9a-f]{32}", target_id):
                raise CloneError(f"Invalid target ID for rename {rename_id}.")
            if not all(isinstance(value, str) and value for value in (target_drive, target_member)):
                raise CloneError(f"Invalid target member for rename {rename_id}.")
            entries.append((target_id, rename_id, target_drive, target_member))
        validated.append((values, entries))
    try:
        with registry.conn:
            registry.conn.execute("BEGIN IMMEDIATE")
            for values, entries in validated:
                rename_id, set_id, drive_id, member_path = values[:4]
                clone_queue._member(registry, set_id, drive_id, member_path)
                expected = {
                    (row["drive_id"], row["relative_path"])
                    for row in registry.conn.execute(
                        "SELECT drive_id, relative_path FROM members WHERE set_id=?", (set_id,)
                    )
                } - {(drive_id, member_path)}
                actual = {(entry[2], entry[3]) for entry in entries}
                if expected != actual or len(actual) != len(entries):
                    raise CloneError(f"Target members do not match the clone set for rename {rename_id}.")
                existing = registry.conn.execute(
                    "SELECT * FROM clone_file_renames WHERE id=?", (rename_id,)
                ).fetchone()
                if existing:
                    old_targets = registry.conn.execute(
                        "SELECT id, rename_id, drive_id, member_path FROM clone_file_rename_targets WHERE rename_id=?",
                        (rename_id,),
                    ).fetchall()
                    if tuple(existing) != (*values, "queued") or {tuple(row) for row in old_targets} != set(entries):
                        raise CloneError(f"Conflicting local rename {rename_id}.")
                    continue
                name = registry.conn.execute(
                    "SELECT name FROM clone_sets WHERE id=?", (set_id,)
                ).fetchone()["name"]
                members = registry.members(name)
                old, new = _relative(values[4]), _relative(values[5])
                _check_other_sets(registry, set_id, members, old, new)
                _check_pending(registry, set_id, members, old, new)
                registry.conn.execute(
                    "INSERT INTO clone_file_renames VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued')", values
                )
                registry.conn.executemany(
                    "INSERT INTO clone_file_rename_targets VALUES (?, ?, ?, ?, 'pending')", entries
                )
    except sqlite3.IntegrityError as exc:
        raise CloneError(f"Invalid or duplicate rename in export: {exc}") from exc


def apply_file_rename(registry: CloneRegistry, rename_id: str,
                      progress: Callable[[str], None] | None = None) -> int:
    """Rename matching targets; missing or offline targets remain pending."""
    rename = _rename(registry, rename_id)
    if rename["status"] != "queued":
        raise CloneError("Finish the original rename before applying it to other members.")
    set_name = registry.conn.execute("SELECT name FROM clone_sets WHERE id=?", (rename["set_id"],)).fetchone()["name"]
    _validate_targets(registry, rename, registry.members(set_name))
    target_ids = [row["id"] for row in targets(registry, rename["id"])]
    for target_id in target_ids:
        with registry.conn:
            registry.conn.execute("BEGIN IMMEDIATE")
            rename = registry.conn.execute("SELECT * FROM clone_file_renames WHERE id=?", (rename["id"],)).fetchone()
            set_name = registry.conn.execute(
                "SELECT name FROM clone_sets WHERE id=?", (rename["set_id"],)
            ).fetchone()["name"]
            members = registry.members(set_name)
            old, new = _relative(rename["old_path"]), _relative(rename["new_path"])
            _validate_targets(registry, rename, members)
            _check_other_sets(registry, rename["set_id"], members, old, new)
            _check_pending(registry, rename["set_id"], members, old, new, exclude=rename["id"])
            target = registry.conn.execute(
                "SELECT * FROM clone_file_rename_targets WHERE id=?", (target_id,)
            ).fetchone()
            if target["status"] == "completed":
                continue
            member = clone_queue._member(registry, rename["set_id"], target["drive_id"], target["member_path"])
            try:
                root = _member_path(member)
            except CloneError as exc:
                if progress:
                    progress(f"Pending {member['drive_name']}: {exc}")
                continue
            _check_registry_path(registry, root / old, False)
            _check_registry_path(registry, root / new, False)
            if progress:
                progress(f"Verifying and renaming {member['drive_name']}:{old}")
            last_report = time.monotonic()

            def heartbeat() -> None:
                nonlocal last_report
                now = time.monotonic()
                if progress and now - last_report >= 5:
                    progress(f"Still verifying {member['drive_name']}:{old}")
                    last_report = now

            if not _rename_one(root, old, new, rename["size"], rename["digest"], heartbeat,
                               rename_id=rename["id"]):
                if progress:
                    progress(f"Pending {member['drive_name']}: a file or required directory is missing.")
                continue
            if _member_path(member) != root:
                raise CloneError("A drive changed during renaming; review both names before retrying.")
            registry.conn.execute("UPDATE clone_file_rename_targets SET status='completed' WHERE id=?",
                                  (target["id"],))
        if progress:
            progress(f"Verified {member['drive_name']}:{new}")
    return registry.conn.execute(
        "SELECT COUNT(*) FROM clone_file_rename_targets WHERE rename_id=? AND status='pending'", (rename["id"],)
    ).fetchone()[0]
